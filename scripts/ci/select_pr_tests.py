#!/usr/bin/env python3
"""Read NUL-delimited changed paths on stdin and emit NUL-delimited pytest targets.

Run from the repository root. Optional arguments are the fixed pytest targets.
"""

import ast
import os
from pathlib import Path
import re
import sys
import tokenize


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


def import_names(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            yield node.module
            yield from (f"{node.module}.{alias.name}" for alias in node.names)


def references(test, module_refs, file_refs):
    with tokenize.open(test) as source:
        text = source.read()
    tree = ast.parse(text, filename=str(test))
    return (
        any(module_refs.search(name) for name in import_names(tree))
        or module_refs.search(text)
        or any(
            file_refs.search(node.value)
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
        )
    )


def alternatives(names):
    return "|".join(re.escape(name) for name in sorted(names)) if names else r"(?!)"


def select_tests(paths):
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

    if files:
        module_refs = re.compile(rf"(?<![\w.])(?:{alternatives(modules)})(?![\w-])")
        file_refs = re.compile(rf"(?<![\w.-])(?:{alternatives(files)})(?![\w.-])")
        root = Path.cwd()
        for test in Path("tests").rglob("*.py"):
            if is_test(test) and test not in selected and test.is_file():
                if not test.resolve().is_relative_to(root):
                    raise ValueError(f"test path escapes the repository: {str(test)!r}")
                if references(test, module_refs, file_refs):
                    selected.add(test)

    return {path.as_posix() for path in selected}


def main():
    try:
        selected = select_tests(changed_paths(sys.stdin.buffer.read()))
        # An entire selected module also includes any fixed node IDs in that module.
        fixed = (target for target in sys.argv[1:] if target.split("::", 1)[0] not in selected)
        targets = [*fixed, *sorted(selected)]
        sys.stdout.buffer.write(b"".join(os.fsencode(target) + b"\0" for target in targets))
    except (OSError, SyntaxError, ValueError) as exc:
        sys.exit(f"PR test selection failed: {exc}")


if __name__ == "__main__":
    main()
