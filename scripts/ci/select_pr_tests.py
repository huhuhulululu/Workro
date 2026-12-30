#!/usr/bin/env python3
"""Read NUL-delimited changed paths on stdin and emit NUL-delimited pytest targets.

Run from the repository root. Positional arguments are the fixed pytest targets.
"""

import argparse
import ast
import json
import os
from pathlib import Path
import re
import sys
import tempfile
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


def read_test(test, *, _ast_cache=None):
    root = Path(os.path.realpath(os.getcwd()))
    resolved = Path(os.path.realpath(test))
    if not resolved.is_relative_to(root):
        raise ValueError(f"test path escapes the repository: {str(test)!r}")
    if _ast_cache is not None and resolved in _ast_cache:
        return _ast_cache[resolved]
    with tokenize.open(test) as source:
        text = source.read()
    parsed = (text, ast.parse(text, filename=str(test)))
    if _ast_cache is not None:
        _ast_cache[resolved] = parsed
    return parsed


def references(test, module_refs, file_refs, *, _ast_cache=None):
    text, tree = read_test(test, _ast_cache=_ast_cache)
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


def platform_sensitive(target, *, _ast_cache=None):
    pending = [Path(target.split("::", 1)[0])]
    seen = set()
    while pending:
        test = pending.pop()
        if test in seen:
            continue
        seen.add(test)
        _, tree = read_test(test, _ast_cache=_ast_cache)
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


def _normalize_repo_path(raw_path):
    name = os.fsdecode(os.fspath(raw_path))
    path = Path(name)
    if not name or path.is_absolute() or ".." in path.parts or path.as_posix() != name:
        raise ValueError(f"invalid changed path: {name!r}")
    return path


def _is_dependency_seed(path):
    if path.suffix != ".py" or not path.parts:
        return False
    parts = path.parts
    if parts[:2] == ("src", "workro") or parts[0] == "scripts":
        return True
    return parts[0] == "tests" and not is_test(path)


_GRAPH_CACHE_ENV = "WORKRO_SELECT_GRAPH"
_GRAPH_CACHE_VERSION = 1


def _read_python_source_and_ast(path, root, *, ast_cache=None):
    resolved = Path(os.path.realpath(path))
    if not resolved.is_relative_to(root):
        raise ValueError(f"module path escapes the repository: {str(path)!r}")
    if ast_cache is not None and resolved in ast_cache:
        return ast_cache[resolved]
    with tokenize.open(path) as source:
        text = source.read()
    parsed = (text, ast.parse(text, filename=str(path)))
    if ast_cache is not None:
        ast_cache[resolved] = parsed
    return parsed


def _read_python_ast(path, root, *, ast_cache=None):
    return _read_python_source_and_ast(path, root, ast_cache=ast_cache)[1]


def _graph_cache_path():
    raw = os.environ.get(_GRAPH_CACHE_ENV, "")
    if not raw:
        return None
    return Path(raw)


def _module_fingerprints(root, repo_modules):
    fingerprints = {}
    for rel_posix, rel in repo_modules.items():
        stat = (root / rel).stat()
        fingerprints[rel_posix] = [stat.st_mtime_ns, stat.st_size]
    return fingerprints


def _load_reverse_deps_cache(cache_path, root, fingerprints):
    if cache_path is None or cache_path.is_symlink() or not cache_path.is_file():
        return None
    try:
        payload = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (
        not isinstance(payload, dict)
        or payload.get("version") != _GRAPH_CACHE_VERSION
        or payload.get("root") != str(root)
        or payload.get("files") != fingerprints
    ):
        return None
    raw_deps = payload.get("reverse_deps")
    valid_keys = set(fingerprints)
    if not isinstance(raw_deps, dict) or set(raw_deps) != valid_keys:
        return None
    reverse_deps = {}
    for mod, deps in raw_deps.items():
        if not isinstance(deps, list) or not all(isinstance(dep, str) and dep in valid_keys for dep in deps):
            return None
        reverse_deps[mod] = set(deps)
    return reverse_deps


def _save_reverse_deps_cache(cache_path, root, fingerprints, reverse_deps):
    if cache_path is None or cache_path.is_symlink():
        return
    parent = cache_path.parent
    if not parent.is_dir():
        return
    payload = {
        "version": _GRAPH_CACHE_VERSION,
        "root": str(root),
        "files": fingerprints,
        "reverse_deps": {mod: sorted(deps) for mod, deps in reverse_deps.items()},
    }
    tmp_path = None
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=cache_path.name + ".", dir=str(parent))
        tmp_path = Path(tmp_name)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, sort_keys=True, separators=(",", ":"))
        if not cache_path.is_symlink():
            os.replace(tmp_path, cache_path)
            tmp_path = None
    except OSError:
        pass
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _module_package(rel):
    parts = rel.parts
    if parts[:2] == ("src", "workro"):
        return parts[1:-1]
    return parts[:-1]


def _resolve_import_targets(importer, imports, repo_modules):
    importer_posix = importer.as_posix()
    for parent in importer.parents:
        if not parent.parts or parent == Path("src"):
            continue
        init_rel = (parent / "__init__.py").as_posix()
        if init_rel in repo_modules and init_rel != importer_posix:
            yield init_rel

    importer_top = importer.parts[0]
    for name in imports:
        if not name:
            continue
        parts = tuple(name.split("."))
        if parts[0] == "workro":
            candidates = (Path("src", *parts),)
        elif parts[0] in ("scripts", "tests"):
            candidates = (Path(*parts),)
        elif importer_top == "tests":
            candidates = (importer.parent.joinpath(*parts), Path("tests", *parts))
        elif importer_top == "scripts":
            candidates = (importer.parent.joinpath(*parts),)
        else:
            candidates = ()

        for candidate in candidates:
            for mod in (candidate.with_suffix(".py"), candidate / "__init__.py"):
                mod_rel = mod.as_posix()
                if mod_rel in repo_modules and mod_rel != importer_posix:
                    yield mod_rel


def module_dependents(changed_paths, repo_root, *, _ast_cache=None):
    """Return sorted repo-relative POSIX test paths transitively depending on changed Python modules."""
    root = Path(os.path.realpath(os.fspath(repo_root)))
    seeds = set()
    for raw_path in changed_paths:
        rel = _normalize_repo_path(raw_path)
        if not _is_dependency_seed(rel):
            continue
        full = root / rel
        if not full.is_file():
            continue
        if not Path(os.path.realpath(full)).is_relative_to(root):
            raise ValueError(f"changed path escapes the repository: {rel.as_posix()!r}")
        seeds.add(rel.as_posix())

    if not seeds:
        return []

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

    cache_path = _graph_cache_path()
    fingerprints = _module_fingerprints(root, repo_modules) if cache_path is not None else None
    reverse_deps = (
        _load_reverse_deps_cache(cache_path, root, fingerprints)
        if cache_path is not None
        else None
    )
    if reverse_deps is None:
        reverse_deps = {mod: set() for mod in repo_modules}
        for rel_posix, rel in repo_modules.items():
            tree = _read_python_ast(root / rel, root, ast_cache=_ast_cache)
            imports = import_names(tree, _module_package(rel))
            for dep in _resolve_import_targets(rel, imports, repo_modules):
                reverse_deps[dep].add(rel_posix)
        if cache_path is not None and fingerprints is not None:
            _save_reverse_deps_cache(cache_path, root, fingerprints, reverse_deps)

    seen = set()
    pending = [seed for seed in seeds if seed in repo_modules]
    while pending:
        current = pending.pop()
        if current in seen:
            continue
        seen.add(current)
        pending.extend(reverse_deps.get(current, ()))

    return sorted(
        mod
        for mod in seen
        if mod.startswith("tests/") and is_test(Path(mod))
    )


def select_tests(paths, *, _ast_cache=None):
    ast_cache = {} if _ast_cache is None else _ast_cache
    changed = [Path(path) for path in paths]
    selected = set()
    files = set()
    modules = set()
    for path in changed:
        parts = path.parts
        if parts[0] == "tests" and is_test(path):
            selected.add(path)
        elif parts[:2] == ("src", "workro") or parts[0] in {"scripts", "bin", "vendor"}:
            files.update((path.as_posix(), path.name))
            if path.suffix == ".py":
                module = path.with_suffix("")
                if module.name == "__init__":
                    module = module.parent
                modules.add(".".join(module.parts[1:] if parts[0] == "src" else module.parts))

    selected.update(Path(test) for test in module_dependents(changed, Path.cwd(), _ast_cache=ast_cache))

    if files:
        module_refs = re.compile(rf"(?<![\w.])(?:{alternatives(modules)})(?![\w-])")
        file_refs = re.compile(rf"(?<![\w.-])(?:{alternatives(files)})(?![\w.-])")
        for test in Path("tests").rglob("*.py"):
            if is_test(test) and test not in selected and test.is_file():
                if references(test, module_refs, file_refs, _ast_cache=ast_cache):
                    selected.add(test)

    return {path.as_posix() for path in selected}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runner-os", help="GitHub Actions runner OS")
    parser.add_argument("fixed", nargs="*")
    args = parser.parse_args()
    try:
        ast_cache = {}
        selected = select_tests(changed_paths(sys.stdin.buffer.read()), _ast_cache=ast_cache)
        # An entire selected module also includes any fixed node IDs in that module.
        fixed = (target for target in args.fixed if target.split("::", 1)[0] not in selected)
        targets = [*fixed, *sorted(selected)]
        if args.runner_os == "macOS":
            targets = [target for target in targets if platform_sensitive(target, _ast_cache=ast_cache)]
        sys.stdout.buffer.write(b"".join(os.fsencode(target) + b"\0" for target in targets))
    except (OSError, SyntaxError, ValueError) as exc:
        sys.exit(f"PR test selection failed: {exc}")


if __name__ == "__main__":
    main()
