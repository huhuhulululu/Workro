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


def _module_name(rel_path):
    module = rel_path.with_suffix("")
    if module.name == "__init__":
        module = module.parent
    return ".".join(module.parts[1:] if rel_path.parts[0] == "src" else module.parts)


def _package_parts(rel_path):
    parts = rel_path.parent.parts
    return parts[1:] if rel_path.parts[0] == "src" else parts


def _is_module_seed(rel_path):
    if rel_path.suffix != ".py":
        return False
    parts = rel_path.parts
    if parts[:2] == ("src", "workro"):
        return True
    if parts[0] == "scripts":
        return True
    return parts[0] == "tests" and not is_test(rel_path)


def _read_ast(path, root):
    if not path.resolve().is_relative_to(root):
        raise ValueError(f"module path escapes the repository: {str(path)!r}")
    with tokenize.open(path) as source:
        text = source.read()
    return ast.parse(text, filename=str(path))


def _resolve_import_targets(name, importer_rel, by_module):
    targets = set()
    if not name:
        return targets

    candidates = [(name, 0)]
    top = name.partition(".")[0]
    if importer_rel.parts[0] == "tests" and top not in {"workro", "scripts", "tests"}:
        parent_parts = importer_rel.parent.parts
        candidates.append((".".join((*parent_parts, name)), len(parent_parts)))
        if importer_rel.parent != Path("tests"):
            candidates.append((f"tests.{name}", 1))
    elif importer_rel.parts[0] == "scripts" and top not in {"workro", "scripts", "tests"}:
        parent_parts = importer_rel.parent.parts
        candidates.append((".".join((*parent_parts, name)), len(parent_parts)))

    for candidate, min_len in candidates:
        parts = candidate.split(".")
        for end in range(len(parts), min_len, -1):
            target = by_module.get(".".join(parts[:end]))
            if target is not None:
                targets.add(target)
    return targets


def module_dependents(changed_paths, repo_root):
    root = Path(os.path.realpath(os.fspath(repo_root)))
    seeds = set()
    for item in changed_paths:
        raw = os.fspath(item)
        rel = Path(raw)
        if not raw or rel.is_absolute() or ".." in rel.parts or rel.as_posix() != raw:
            raise ValueError(f"invalid changed path: {raw!r}")
        if not _is_module_seed(rel):
            continue
        candidate = root / rel
        if candidate.is_file():
            if not candidate.resolve().is_relative_to(root):
                raise ValueError(f"changed path escapes the repository: {raw!r}")
            seeds.add(rel)

    if not seeds:
        return []

    modules = []
    by_module = {}
    for base in (root / "src" / "workro", root / "scripts", root / "tests"):
        if not base.is_dir():
            continue
        for path in base.rglob("*.py"):
            if not path.is_file():
                continue
            rel = path.relative_to(root)
            modules.append((rel, path))
            by_module[_module_name(rel)] = rel

    module_set = {rel for rel, _ in modules}
    dependents = {}
    for rel, path in modules:
        # Importing a module executes its enclosing package initializers.
        for parent in rel.parents:
            if not parent.parts:
                continue
            init_rel = parent / "__init__.py"
            if init_rel != rel and init_rel in module_set:
                dependents.setdefault(init_rel, set()).add(rel)

        tree = _read_ast(path, root)
        package = _package_parts(rel)
        for name in import_names(tree, package):
            for target in _resolve_import_targets(name, rel, by_module):
                if target != rel:
                    dependents.setdefault(target, set()).add(rel)

    visited = set(seeds)
    pending = list(seeds)
    while pending:
        current = pending.pop()
        for dep in dependents.get(current, ()):
            if dep not in visited:
                visited.add(dep)
                pending.append(dep)

    return sorted(
        rel.as_posix()
        for rel in visited
        if rel.parts[0] == "tests" and is_test(rel)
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
                modules.add(_module_name(path))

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
