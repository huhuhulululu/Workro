#!/usr/bin/env python3
"""Read NUL-delimited changed paths on stdin and emit NUL-delimited pytest targets.

Run from the repository root. Positional arguments are the fixed pytest targets.
"""

import argparse
import ast
import os
from pathlib import Path
import re
import sys
import tokenize


PLATFORM_MODULES = {"pty", "subprocess", "select", "signal", "termios"}
PLATFORM_NAMES = {
    "os.fork", "os.kill", "time.sleep", "time.monotonic", "time.monotonic_ns",
    "time.time", "time.time_ns",
}
DATETIME_CLOCKS = {"datetime.datetime.now", "datetime.datetime.utcnow"}


def is_test(path):
    return path.suffix == ".py" and (path.name.startswith("test_") or path.name.endswith("_test.py"))


def changed_paths(data):
    if data and not data.endswith(b"\0"):
        raise ValueError("expected NUL-delimited changed paths")
    for raw in data.split(b"\0")[:-1]:
        name = os.fsdecode(raw)
        path = Path(name)
        if not name or path.is_absolute() or ".." in path.parts or path.as_posix() != name:
            raise ValueError(f"invalid changed path: {name!r}")
        if path.is_file():
            yield path


def import_names(tree, package=()):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level <= len(package):
            module = node.module or ""
            if node.level:
                prefix = ".".join(package[:len(package) - node.level + 1])
                module = f"{prefix}.{module}" if module else prefix
            yield module
            yield from (f"{module}.{alias.name}" for alias in node.names if alias.name != "*")


def read_test(test):
    if not test.resolve().is_relative_to(Path.cwd().resolve()):
        raise ValueError(f"test path escapes the repository: {str(test)!r}")
    with tokenize.open(test) as source:
        text = source.read()
    return text, ast.parse(text, filename=str(test))


def references(test, module_refs, file_refs):
    text, tree = read_test(test)
    return (
        any(module_refs.search(name) for name in import_names(tree))
        or module_refs.search(text)
        or any(
            file_refs.search(node.value)
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
        )
    )


def qualified_name(node, aliases):
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        return ".".join([aliases.get(node.id, node.id), *reversed(parts)])
    return ""


def sensitive_usage(tree):
    aliases = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            aliases.update((alias.asname, alias.name) for alias in node.names if alias.asname)
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            aliases.update((alias.asname or alias.name, f"{node.module}.{alias.name}") for alias in node.names)

    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and qualified_name(node, aliases) in PLATFORM_NAMES:
            return True
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "wait":
            # A positional argument or unpacked keywords can carry a timeout.
            if node.args or any(keyword.arg in ("timeout", None) for keyword in node.keywords):
                return True
        if isinstance(node, (ast.BinOp, ast.Compare)) and any(
            isinstance(part, ast.Call) and qualified_name(part.func, aliases) in DATETIME_CLOCKS
            for part in ast.walk(node)
        ):
            return True
    return False


def test_import_paths(test, imports):
    for package in test.parents:
        # Importing a module can execute its package initializers.
        if package.parts and (package / "__init__.py").is_file():
            yield package / "__init__.py"

    for name in imports:
        path = Path(*name.split("."))
        if path == Path("tests"):
            continue  # The package initializer is already included above.
        candidates = (path,) if path.parts[0] == "tests" else (test.parent / path, Path("tests") / path)
        for candidate in candidates:
            for module in (candidate.with_suffix(".py"), candidate / "__init__.py"):
                if module.is_file():
                    yield module


def platform_sensitive(target):
    pending = [Path(target.split("::", 1)[0])]
    seen = set()
    while pending:
        test = pending.pop()
        if test in seen:
            continue
        seen.add(test)
        _, tree = read_test(test)
        package = test.parent.parts if test.parts[0] == "tests" else ()
        imports = list(import_names(tree, package))
        if any(name.partition(".")[0] in PLATFORM_MODULES or name in PLATFORM_NAMES for name in imports):
            return True
        if sensitive_usage(tree):
            return True
        if package:
            pending.extend(test_import_paths(test, imports))
    return False


def alternatives(names):
    return "|".join(re.escape(name) for name in sorted(names)) if names else r"(?!)"


def _normalize_rel_path(raw):
    name = os.fspath(raw)
    if not isinstance(name, str):
        name = os.fsdecode(name)
    path = Path(name)
    if not name or path.is_absolute() or ".." in path.parts or path.as_posix() != name:
        raise ValueError(f"invalid changed path: {name!r}")
    return path


def _is_module_seed(path):
    if path.suffix != ".py":
        return False
    parts = path.parts
    if parts[:2] == ("src", "workro") or parts[0] == "scripts":
        return True
    return parts[0] == "tests" and not is_test(path)


def _module_name_for(rel):
    mod = rel.with_suffix("")
    if mod.name == "__init__":
        mod = mod.parent
    parts = mod.parts[1:] if rel.parts[0] == "src" else mod.parts
    return ".".join(parts)


def _package_parts_for(rel):
    parent_parts = rel.parent.parts
    return parent_parts[1:] if rel.parts[0] == "src" else parent_parts


def _iter_repo_python_files(root):
    for base in ("src/workro", "scripts", "tests"):
        base_dir = root / base
        if not base_dir.is_dir():
            continue
        for full in base_dir.rglob("*.py"):
            rel = full.relative_to(root)
            resolved = full.resolve()
            if not resolved.is_relative_to(root):
                raise ValueError(f"module path escapes the repository: {rel.as_posix()!r}")
            if full.is_file():
                yield rel, full


def _add_package_init_edges(package_parts, rel_posix, package_inits, reverse_deps):
    for length in range(1, len(package_parts) + 1):
        prefix = ".".join(package_parts[:length])
        init_path = package_inits.get(prefix)
        if init_path and init_path != rel_posix:
            reverse_deps.setdefault(init_path, set()).add(rel_posix)


def module_dependents(changed_paths, repo_root):
    """Return sorted repo-relative POSIX test paths transitively depending on changed modules."""
    root = Path(os.path.realpath(os.fspath(repo_root)))
    seeds = set()
    for raw in changed_paths:
        rel = _normalize_rel_path(raw)
        if not _is_module_seed(rel):
            continue
        full = root / rel
        if full.exists() or full.is_symlink():
            if not full.resolve().is_relative_to(root):
                raise ValueError(f"changed path escapes the repository: {rel.as_posix()!r}")
            if full.is_file():
                seeds.add(rel.as_posix())
    if not seeds:
        return []

    scanned = list(_iter_repo_python_files(root))
    mod_to_paths = {}
    package_inits = {}
    for rel, _ in scanned:
        rel_posix = rel.as_posix()
        mod_name = _module_name_for(rel)
        mod_to_paths.setdefault(mod_name, set()).add(rel_posix)
        if rel.name == "__init__.py":
            package_inits[mod_name] = rel_posix

    reverse_deps = {}
    for rel, full in scanned:
        rel_posix = rel.as_posix()
        package = _package_parts_for(rel)
        _add_package_init_edges(package, rel_posix, package_inits, reverse_deps)

        with tokenize.open(full) as source:
            tree = ast.parse(source.read(), filename=str(full))

        top_dir = rel.parts[0]
        for name in import_names(tree, package):
            if not name:
                continue
            candidates = [name]
            if top_dir in {"tests", "scripts"} and name.partition(".")[0] not in {"workro", "scripts", "tests"}:
                if package:
                    candidates.append(f"{'.'.join(package)}.{name}")
                candidates.append(f"{top_dir}.{name}")

            for cand in candidates:
                targets = mod_to_paths.get(cand)
                if not targets:
                    continue
                for target in targets:
                    if target != rel_posix:
                        reverse_deps.setdefault(target, set()).add(rel_posix)
                cand_parts = cand.split(".")
                if len(cand_parts) > 1:
                    _add_package_init_edges(cand_parts[:-1], rel_posix, package_inits, reverse_deps)

    visited = set(seeds)
    pending = list(seeds)
    while pending:
        current = pending.pop()
        for dependent in reverse_deps.get(current, ()):
            if dependent not in visited:
                visited.add(dependent)
                pending.append(dependent)

    return sorted(
        path for path in visited
        if path.startswith("tests/") and is_test(Path(path))
    )


def select_tests(paths):
    paths = list(paths)
    selected = set()
    files = set()
    modules = set()
    for path in paths:
        parts = path.parts
        if parts[0] == "tests" and is_test(path):
            selected.add(path)
        elif parts[:2] == ("src", "workro") or parts[0] in {"scripts", "bin"}:
            files.update((path.as_posix(), path.name))
            if path.suffix == ".py":
                module = path.with_suffix("")
                if module.name == "__init__":
                    module = module.parent
                modules.add(".".join(module.parts[1:] if parts[0] == "src" else module.parts))

    selected.update(Path(dep) for dep in module_dependents(paths, Path.cwd()))

    if files:
        module_refs = re.compile(rf"(?<![\w.])(?:{alternatives(modules)})(?![\w-])")
        file_refs = re.compile(rf"(?<![\w.-])(?:{alternatives(files)})(?![\w.-])")
        for test in Path("tests").rglob("*.py"):
            if is_test(test) and test not in selected and test.is_file():
                if references(test, module_refs, file_refs):
                    selected.add(test)

    return {path.as_posix() for path in selected}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runner-os", help="GitHub Actions runner OS")
    parser.add_argument("fixed", nargs="*")
    args = parser.parse_args()
    try:
        selected = select_tests(changed_paths(sys.stdin.buffer.read()))
        # An entire selected module also includes any fixed node IDs in that module.
        fixed = (target for target in args.fixed if target.split("::", 1)[0] not in selected)
        targets = [*fixed, *sorted(selected)]
        if args.runner_os == "macOS":
            targets = [target for target in targets if platform_sensitive(target)]
        sys.stdout.buffer.write(b"".join(os.fsencode(target) + b"\0" for target in targets))
    except (OSError, SyntaxError, ValueError) as exc:
        sys.exit(f"PR test selection failed: {exc}")


if __name__ == "__main__":
    main()
