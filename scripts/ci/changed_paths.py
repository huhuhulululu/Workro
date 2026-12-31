#!/usr/bin/env python3
"""Parse NUL-delimited `git diff --name-status -z -M` output and emit affected pytest targets.

Run from the repository root. Reads NUL-delimited name-status records on stdin and
writes NUL-delimited repo-relative POSIX pytest targets to stdout.
"""

import argparse
import ast
import os
from pathlib import Path
import re
import sys
import tokenize

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts.ci import select_pr_tests


_SINGLE_PATH_STATUS_RE = re.compile(r"^(?:[ADT]|M([0-9]{1,3})?)$")
_TWO_PATH_STATUS_RE = re.compile(r"^[RC]([0-9]{1,3})$")


def _validate_repo_path(raw_path):
    """Validate and normalize a repo-relative POSIX path, failing closed on unsafe inputs."""
    if isinstance(raw_path, bytes):
        try:
            name = raw_path.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError(f"non-UTF-8 path in diff: {raw_path!r}") from exc
    else:
        name = os.fsdecode(os.fspath(raw_path))

    if (
        not name
        or "\0" in name
        or "\n" in name
        or "\r" in name
        or "\\" in name
        or name.startswith("-")
    ):
        raise ValueError(f"invalid changed path: {name!r}")

    path = Path(name)
    if (
        not path.parts
        or path.is_absolute()
        or ".." in path.parts
        or "." in path.parts
        or path.as_posix() != name
    ):
        raise ValueError(f"invalid changed path: {name!r}")
    return path


def _ensure_within_repo(path, root):
    resolved = Path(os.path.realpath(root / path))
    if not resolved.is_relative_to(root):
        raise ValueError(f"changed path escapes the repository: {path.as_posix()!r}")
    return resolved


def parse_name_status_z(data):
    """Parse NUL-delimited `git diff --name-status -z -M` bytes into validated repo-relative paths.

    Includes both old and new paths for renames (`R...`) and copies (`C...`), and paths for
    deleted (`D`), added (`A`), modified (`M...`), and type-changed (`T`) entries.
    Raises ValueError on malformed, truncated, unknown, or unsafe records.
    """
    if not isinstance(data, (bytes, bytearray)):
        raise ValueError("expected bytes for NUL-delimited git diff --name-status -z output")
    if not data:
        return []
    if not data.endswith(b"\0"):
        raise ValueError("expected NUL-terminated git diff --name-status -z output")

    tokens = bytes(data).split(b"\0")[:-1]
    parsed = []
    seen = set()
    index = 0
    total = len(tokens)

    while index < total:
        raw_status = tokens[index]
        try:
            status = raw_status.decode("ascii")
        except UnicodeDecodeError as exc:
            raise ValueError(f"malformed git diff status: {raw_status!r}") from exc

        two_match = _TWO_PATH_STATUS_RE.match(status)
        if two_match:
            score = int(two_match.group(1))
            if score > 100:
                raise ValueError(f"invalid git diff status score: {status!r}")
            if index + 2 >= total:
                raise ValueError(f"truncated {status!r} record in git diff --name-status -z output")
            record_paths = (
                _validate_repo_path(tokens[index + 1]),
                _validate_repo_path(tokens[index + 2]),
            )
            index += 3
        else:
            single_match = _SINGLE_PATH_STATUS_RE.match(status)
            if not single_match:
                raise ValueError(f"malformed git diff status: {status!r}")
            if single_match.group(1) is not None and int(single_match.group(1)) > 100:
                raise ValueError(f"invalid git diff status score: {status!r}")
            if index + 1 >= total:
                raise ValueError(f"truncated {status!r} record in git diff --name-status -z output")
            record_paths = (_validate_repo_path(tokens[index + 1]),)
            index += 2

        for rel in record_paths:
            rel_posix = rel.as_posix()
            if rel_posix not in seen:
                seen.add(rel_posix)
                parsed.append(rel_posix)

    return parsed


def _expand_import_prefixes(imports):
    seen = set()
    for name in imports:
        if not name:
            continue
        parts = name.split(".")
        for end in range(1, len(parts) + 1):
            candidate = ".".join(parts[:end])
            if candidate not in seen:
                seen.add(candidate)
                yield candidate


def _collect_repo_modules(root):
    repo_modules = {}
    for base in (Path("src/workro"), Path("scripts"), Path("tests")):
        base_dir = root / base
        if not base_dir.is_dir():
            continue
        for file_path in sorted(base_dir.rglob("*.py")):
            if not file_path.is_file():
                continue
            resolved = Path(os.path.realpath(file_path))
            if not resolved.is_relative_to(root):
                raise ValueError(f"module path escapes the repository: {str(file_path)!r}")
            rel = file_path.relative_to(root)
            repo_modules[rel.as_posix()] = rel
    return repo_modules


def _read_python_text_and_ast(path, root):
    resolved = Path(os.path.realpath(path))
    if not resolved.is_relative_to(root):
        raise ValueError(f"module path escapes the repository: {str(path)!r}")
    with tokenize.open(path) as source:
        text = source.read()
    return text, ast.parse(text, filename=str(path))


def _references_text_or_ast(rel, root, module_refs, file_refs):
    text, tree = _read_python_text_and_ast(root / rel, root)
    package = select_pr_tests._module_package(rel)
    return (
        any(module_refs.search(name) for name in select_pr_tests.import_names(tree, package))
        or bool(module_refs.search(text))
        or any(
            file_refs.search(node.value)
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
        )
    )


def select_tests_for_paths(paths, repo_root):
    """Return sorted repo-relative POSIX test paths affected by changed, deleted, or renamed paths."""
    root = Path(os.path.realpath(os.fspath(repo_root)))
    normalized = []
    for raw in paths:
        rel = _validate_repo_path(raw)
        _ensure_within_repo(rel, root)
        normalized.append(rel)

    if not normalized:
        return []

    selected = set()
    dependent_seeds = set()
    missing_py_seeds = set()
    exact_files = set()
    bare_basenames = set()
    modules = set()

    for rel in normalized:
        rel_posix = rel.as_posix()
        parts = rel.parts
        exists = (root / rel).is_file()

        selected.update(select_pr_tests.non_py_guard_tests(rel, root))

        if parts[0] == "tests" and select_pr_tests.is_test(rel):
            if exists:
                selected.add(rel_posix)
            continue

        if select_pr_tests._is_dependency_seed(rel):
            if exists:
                dependent_seeds.add(rel_posix)
            else:
                missing_py_seeds.add(rel_posix)

        if parts[:2] == ("src", "workro") or parts[0] in {"scripts", "bin", "vendor"}:
            exact_files.add(rel_posix)
            if select_pr_tests._bare_basename_eligible(rel):
                bare_basenames.add(rel.name)
            if rel.suffix == ".py":
                module = rel.with_suffix("")
                if module.name == "__init__":
                    module = module.parent
                modules.add(".".join(module.parts[1:] if parts[0] == "src" else module.parts))

    if missing_py_seeds:
        repo_modules = _collect_repo_modules(root)
        all_module_keys = set(repo_modules) | missing_py_seeds
        for rel_posix, rel in repo_modules.items():
            tree = select_pr_tests._read_python_ast(root / rel, root)
            imports = _expand_import_prefixes(
                select_pr_tests.import_names(tree, select_pr_tests._module_package(rel))
            )
            targets = set(select_pr_tests._resolve_import_targets(rel, imports, all_module_keys))
            if targets & missing_py_seeds:
                if rel.parts[0] == "tests" and select_pr_tests.is_test(rel):
                    selected.add(rel_posix)
                elif select_pr_tests._is_dependency_seed(rel):
                    dependent_seeds.add(rel_posix)

    tests_dir = root / "tests"
    if (exact_files or bare_basenames) and tests_dir.is_dir():
        module_refs = re.compile(rf"(?<![\w.])(?:{select_pr_tests.alternatives(modules)})(?![\w-])")
        exact_file_refs = re.compile(rf"(?<![\w.-])(?:{select_pr_tests.alternatives(exact_files)})(?![\w.-])")
        bare_refs = (
            re.compile(rf"(?<![\w.-])(?:{select_pr_tests.alternatives(bare_basenames)})(?![\w.-])")
            if bare_basenames
            else None
        )
        bare_hits = {name: [] for name in bare_basenames}
        for py_file in sorted(tests_dir.rglob("*.py")):
            if not py_file.is_file():
                continue
            rel = py_file.relative_to(root)
            rel_posix = rel.as_posix()
            if rel_posix in selected or rel_posix in dependent_seeds:
                continue
            text, tree = _read_python_text_and_ast(root / rel, root)
            package = select_pr_tests._module_package(rel)
            direct_match = (
                any(module_refs.search(name) for name in select_pr_tests.import_names(tree, package))
                or bool(module_refs.search(text))
                or any(
                    exact_file_refs.search(node.value)
                    for node in ast.walk(tree)
                    if isinstance(node, ast.Constant) and isinstance(node.value, str)
                )
            )
            if direct_match:
                if select_pr_tests.is_test(rel):
                    selected.add(rel_posix)
                elif select_pr_tests._is_dependency_seed(rel):
                    dependent_seeds.add(rel_posix)
            elif bare_refs is not None:
                for hit in select_pr_tests._matched_bare_basenames(tree, bare_refs):
                    if hit in bare_hits:
                        bare_hits[hit].append((rel, rel_posix))
        for hits in bare_hits.values():
            if len(hits) <= select_pr_tests.BARE_BASENAME_MAX_TESTS:
                for rel, rel_posix in hits:
                    if select_pr_tests.is_test(rel):
                        selected.add(rel_posix)
                    elif select_pr_tests._is_dependency_seed(rel):
                        dependent_seeds.add(rel_posix)

    selected.update(select_pr_tests.module_dependents(sorted(dependent_seeds), root))
    return sorted(target for target in selected if (root / target).is_file())


def select_tests_from_diff(data, repo_root):
    """Parse `git diff --name-status -z -M` bytes and return affected sorted test paths."""
    return select_tests_for_paths(parse_name_status_z(data), repo_root)


def macos_targets(targets):
    """Keep only the platform-sensitive targets that need a macOS runner.

    Paths are resolved against the current working directory, which must be the repository root.
    """
    return [target for target in targets if select_pr_tests.platform_sensitive(target)]


# Tests that skip on macOS by design. A skip fails CI, so macOS runs deselect them.
LINUX_ONLY_TESTS = ("tests/test_remote_dispatch.py::RunWaitProcessGroupTests",)


def _all_test_paths(root):
    tests_dir = root / "tests"
    if not tests_dir.is_dir():
        return []
    found = []
    for py_file in sorted(tests_dir.rglob("*.py")):
        rel = py_file.relative_to(root)
        if not py_file.is_file() or not select_pr_tests.is_test(rel):
            continue
        _ensure_within_repo(rel, root)
        found.append(rel.as_posix())
    return found


def macos_suite_targets(repo_root):
    """Return the sorted macOS platform-sensitive test modules for a full (non-PR) macOS run.

    This is the set `--runner-os macOS` keeps when every test module is selected. Run from the
    repository root: platform sensitivity is resolved against the current working directory.
    """
    root = Path(os.path.realpath(os.fspath(repo_root)))
    if root != Path(os.path.realpath(os.getcwd())):
        raise ValueError("macOS suite selection must run from the repository root")
    return sorted(macos_targets(_all_test_paths(root)))


def _skips_off_linux(decorator):
    """True for `unittest.skipUnless(<linux check>, ...)` or `unittest.skipIf(<darwin check>, ...)`."""
    if not isinstance(decorator, ast.Call) or not decorator.args:
        return False
    func = decorator.func
    name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
    if name not in ("skipUnless", "skipIf"):
        return False
    condition = decorator.args[0]
    strings = {
        node.value.lower()
        for node in ast.walk(condition)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    }
    mentions_platform = any(
        isinstance(node, ast.Attribute) and node.attr in ("platform", "system")
        for node in ast.walk(condition)
    )
    if not mentions_platform:
        return False
    if name == "skipUnless":
        return any(value.startswith("linux") for value in strings)
    return any(value in ("darwin", "macos") for value in strings)


def linux_only_node_ids(targets, repo_root):
    """Return sorted pytest node IDs among `targets` that skip off Linux and must be deselected on macOS.

    Combines LINUX_ONLY_TESTS with test classes and methods decorated with a Linux-only skip.
    IDs already covered by a broader listed prefix are dropped.
    """
    root = Path(os.path.realpath(os.fspath(repo_root)))
    modules = {target.split("::", 1)[0] for target in targets}
    found = {node_id for node_id in LINUX_ONLY_TESTS if node_id.split("::", 1)[0] in modules}
    for module in sorted(modules):
        rel = _validate_repo_path(module)
        _ensure_within_repo(rel, root)
        if not (root / rel).is_file():
            continue
        tree = select_pr_tests._read_python_ast(root / rel, root)
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if any(_skips_off_linux(d) for d in node.decorator_list):
                    found.add(f"{module}::{node.name}")
                    continue
            if isinstance(node, ast.ClassDef):
                for member in node.body:
                    if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(
                        _skips_off_linux(d) for d in member.decorator_list
                    ):
                        found.add(f"{module}::{node.name}::{member.name}")
    return sorted(
        node_id
        for node_id in found
        if not any(node_id != other and node_id.startswith(other + "::") for other in found)
    )


def _write_records(records):
    sys.stdout.buffer.write(b"".join(os.fsencode(record) + b"\0" for record in records))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runner-os", help="GitHub Actions runner OS")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--full-suite",
        action="store_true",
        help="ignore stdin and emit every test module for the runner OS (macOS: platform-sensitive only)",
    )
    mode.add_argument(
        "--linux-only",
        action="store_true",
        help="ignore stdin and emit node IDs that skip off Linux, for pytest --deselect on macOS",
    )
    args = parser.parse_args()
    try:
        if args.full_suite:
            if args.runner_os == "macOS":
                _write_records(macos_suite_targets(Path.cwd()))
            else:
                _write_records(_all_test_paths(Path(os.path.realpath(os.getcwd()))))
            return
        if args.linux_only:
            root = Path(os.path.realpath(os.getcwd()))
            _write_records(linux_only_node_ids(_all_test_paths(root), root))
            return
        targets = select_tests_from_diff(sys.stdin.buffer.read(), Path.cwd())
        if args.runner_os == "macOS":
            targets = macos_targets(targets)
        _write_records(targets)
    except (OSError, SyntaxError, ValueError) as exc:
        sys.exit(f"PR changed-path test selection failed: {exc}")


if __name__ == "__main__":
    main()
