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


def _iter_module_level_stmts(stmts):
    """Yield statements at module scope (descending into if/try/with/loop, not def/class bodies)."""
    try_star = getattr(ast, "TryStar", ())
    for node in stmts:
        yield node
        if isinstance(node, (ast.If, ast.Try, ast.With, ast.For, ast.While)) or (
            try_star and isinstance(node, try_star)
        ):
            yield from _iter_module_level_stmts(getattr(node, "body", ()))
            yield from _iter_module_level_stmts(getattr(node, "orelse", ()))
            yield from _iter_module_level_stmts(getattr(node, "finalbody", ()))
            for handler in getattr(node, "handlers", ()):
                yield from _iter_module_level_stmts(handler.body)


def _import_from_names(node, package=()):
    if node.level > len(package):
        return
    module = node.module or ""
    if node.level:
        prefix = ".".join(package[:len(package) - node.level + 1])
        module = f"{prefix}.{module}" if module else prefix
    yield module
    yield from (f"{module}.{alias.name}" for alias in node.names if alias.name != "*")


def top_level_import_names(tree, package=()):
    """Yield only module-scope import names, skipping lazy imports inside def/class bodies."""
    for node in _iter_module_level_stmts(tree.body):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            yield from _import_from_names(node, package)


def _literal_all_names(tree):
    names = set()
    for node in _iter_module_level_stmts(tree.body):
        if isinstance(node, ast.Assign):
            targets = node.targets
            value = node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets = [node.target]
            value = node.value
        else:
            continue
        if any(isinstance(t, ast.Name) and t.id == "__all__" for t in targets):
            if isinstance(value, (ast.List, ast.Tuple, ast.Set)):
                for elt in value.elts:
                    if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                        names.add(elt.value)
    return names


def _facade_reexport_imports(rel, tree, package=()):
    """Yield top-level imports that a non-test module re-exports as a facade.

    Prevents lazy/function-body imports and ordinary consumer imports from
    transitively exploding across the entire codebase, while preserving
    re-export facades (__init__.py, pure shim modules, wildcard `from X import *`,
    explicit `__all__` re-exports, and subclassed prefix submodules like
    `scheduler.py` wrapping `scheduler_runtime.py`).
    """
    if rel.name == "__init__.py":
        yield from top_level_import_names(tree, package)
        return
    stmts = list(_iter_module_level_stmts(tree.body))
    has_defs = any(isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) for n in stmts)
    if not has_defs:
        yield from top_level_import_names(tree, package)
        return

    exported = _literal_all_names(tree)
    subclassed_names = set()
    for node in stmts:
        if isinstance(node, ast.ClassDef):
            for base in node.bases:
                if isinstance(base, ast.Name):
                    subclassed_names.add(base.id)

    stem_prefix = f"{rel.stem}_"
    for node in stmts:
        if not isinstance(node, ast.ImportFrom) or node.level > len(package):
            continue
        if any(alias.name == "*" for alias in node.names):
            yield from _import_from_names(node, package)
            continue
        module_leaf = (node.module or "").rsplit(".", 1)[-1]
        for alias in node.names:
            bound = alias.asname or alias.name
            if bound in exported or (module_leaf.startswith(stem_prefix) and bound in subclassed_names):
                yield from _import_from_names(node, package)
                break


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
    return parts[:2] == ("src", "workro") or parts[0] in ("scripts", "tests")


_GRAPH_CACHE_ENV = "WORKRO_SELECT_GRAPH"
_GRAPH_CACHE_VERSION = 2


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


def _validate_reverse_map(raw_map, valid_keys):
    if not isinstance(raw_map, dict) or set(raw_map) != valid_keys:
        return None
    parsed = {}
    for mod, deps in raw_map.items():
        if not isinstance(deps, list) or not all(isinstance(dep, str) and dep in valid_keys for dep in deps):
            return None
        parsed[mod] = set(deps)
    return parsed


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
    valid_keys = set(fingerprints)
    facade_deps = _validate_reverse_map(payload.get("facade_reverse_deps"), valid_keys)
    test_deps = _validate_reverse_map(payload.get("test_reverse_deps"), valid_keys)
    if facade_deps is None or test_deps is None:
        return None
    return facade_deps, test_deps


def _save_reverse_deps_cache(cache_path, root, fingerprints, facade_reverse_deps, test_reverse_deps):
    if cache_path is None or cache_path.is_symlink():
        return
    parent = cache_path.parent
    if not parent.is_dir():
        return
    payload = {
        "version": _GRAPH_CACHE_VERSION,
        "root": str(root),
        "files": fingerprints,
        "facade_reverse_deps": {mod: sorted(deps) for mod, deps in facade_reverse_deps.items()},
        "test_reverse_deps": {mod: sorted(deps) for mod, deps in test_reverse_deps.items()},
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


def _tests_only_reverse_deps(root, test_modules, seeds, *, ast_cache=None):
    """Build exact reverse-import edges reachable from test-only seeds without parsing unrelated files."""
    active_mods = {seed for seed in seeds if seed in test_modules}
    if not active_mods:
        return {}
    texts = {}
    for rel_posix, rel in test_modules.items():
        full = root / rel
        resolved = Path(os.path.realpath(full))
        if ast_cache is not None and resolved in ast_cache:
            texts[rel_posix] = ast_cache[resolved][0]
        else:
            with tokenize.open(full) as source:
                texts[rel_posix] = source.read()

    active_stems = {test_modules[mod].stem for mod in active_mods}
    active_init_dirs = set()
    parsed = set()
    test_reverse_deps = {mod: set() for mod in test_modules}

    while active_stems or active_init_dirs:
        next_stems = set()
        next_init_dirs = set()
        for rel_posix, rel in test_modules.items():
            if rel_posix in parsed:
                continue
            text = texts[rel_posix]
            matches_dir = bool(active_init_dirs) and any(p in active_init_dirs for p in rel.parents)
            if not matches_dir and not any(stem in text for stem in active_stems):
                continue
            parsed.add(rel_posix)
            tree = _read_python_ast(root / rel, root, ast_cache=ast_cache)
            imports = import_names(tree, _module_package(rel))
            deps = set(_resolve_import_targets(rel, imports, test_modules))
            for dep in deps:
                test_reverse_deps[dep].add(rel_posix)
            if deps & active_mods:
                active_mods.add(rel_posix)
                if rel.name == "__init__.py":
                    next_init_dirs.add(rel.parent)
                    if rel.parent.name:
                        next_stems.add(rel.parent.name)
                else:
                    next_stems.add(rel.stem)
        active_stems = next_stems
        active_init_dirs = next_init_dirs

    return test_reverse_deps


def module_dependents(changed_paths, repo_root, *, _ast_cache=None):
    """Return sorted repo-relative POSIX test paths depending on changed Python modules.

    For source/script edits, traverses top-level facade re-exports (never lazy
    in-function imports or arbitrary consumer chains), shared test helpers, and
    direct test importers. For edited `tests/test_*.py` files, also follows
    cross-test imports so dependent test suites are selected.
    """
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

    tests_only = all(seed.startswith("tests/") and not seed.endswith("/__init__.py") for seed in seeds)
    scan_bases = (Path("tests"),) if tests_only else (Path("src/workro"), Path("scripts"), Path("tests"))

    repo_modules = {}
    for base in scan_bases:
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

    if tests_only:
        facade_reverse_deps = {}
        test_reverse_deps = _tests_only_reverse_deps(root, repo_modules, seeds, ast_cache=_ast_cache)
    else:
        cache_path = _graph_cache_path()
        fingerprints = _module_fingerprints(root, repo_modules) if cache_path is not None else None
        cached_graphs = (
            _load_reverse_deps_cache(cache_path, root, fingerprints)
            if cache_path is not None
            else None
        )
        if cached_graphs is None:
            facade_reverse_deps = {mod: set() for mod in repo_modules}
            test_reverse_deps = {mod: set() for mod in repo_modules}
            for rel_posix, rel in repo_modules.items():
                tree = _read_python_ast(root / rel, root, ast_cache=_ast_cache)
                package = _module_package(rel)
                if rel.parts[0] == "tests":
                    imports = import_names(tree, package)
                    for dep in _resolve_import_targets(rel, imports, repo_modules):
                        test_reverse_deps[dep].add(rel_posix)
                else:
                    imports = _facade_reexport_imports(rel, tree, package)
                    for dep in _resolve_import_targets(rel, imports, repo_modules):
                        facade_reverse_deps[dep].add(rel_posix)
            if cache_path is not None and fingerprints is not None:
                _save_reverse_deps_cache(
                    cache_path, root, fingerprints, facade_reverse_deps, test_reverse_deps
                )
        else:
            facade_reverse_deps, test_reverse_deps = cached_graphs

    code_seeds = []
    helper_seeds = []
    test_seeds = []
    for seed in seeds:
        if seed not in repo_modules:
            continue
        rel = repo_modules[seed]
        if rel.parts[0] != "tests":
            code_seeds.append(seed)
        elif is_test(rel):
            test_seeds.append(seed)
        else:
            helper_seeds.append(seed)

    selected_tests = set()
    pending_helpers = list(helper_seeds)

    # 1) Source/script seeds -> transitive facade re-exports -> direct test & helper importers.
    seen_code = set()
    pending_code = list(code_seeds)
    while pending_code:
        current = pending_code.pop()
        if current in seen_code:
            continue
        seen_code.add(current)
        pending_code.extend(facade_reverse_deps.get(current, ()))

    for mod in seen_code:
        for importer in test_reverse_deps.get(mod, ()):
            if is_test(repo_modules[importer]):
                selected_tests.add(importer)
            else:
                pending_helpers.append(importer)

    # 2) Shared test helpers -> transitive helper chain -> direct test importers.
    seen_helpers = set()
    while pending_helpers:
        current = pending_helpers.pop()
        if current in seen_helpers:
            continue
        seen_helpers.add(current)
        for importer in test_reverse_deps.get(current, ()):
            if is_test(repo_modules[importer]):
                selected_tests.add(importer)
            elif importer not in seen_helpers:
                pending_helpers.append(importer)

    # 3) Edited test_*.py seeds -> transitive cross-test/helper dependents (excluding
    #    unreferenced self seeds so module_dependents returns actual dependents).
    seen_from_tests = set()
    pending_from_tests = []
    for seed in test_seeds:
        pending_from_tests.extend(test_reverse_deps.get(seed, ()))
    while pending_from_tests:
        current = pending_from_tests.pop()
        if current in seen_from_tests:
            continue
        seen_from_tests.add(current)
        if is_test(repo_modules[current]):
            selected_tests.add(current)
        pending_from_tests.extend(test_reverse_deps.get(current, ()))

    return sorted(selected_tests)


BARE_BASENAME_MAX_TESTS = 40

GENERIC_BASENAMES = frozenset({
    "workro",
    "README.md",
    "__init__.py",
    "SKILL.md",
    "pyproject.toml",
})


def non_py_guard_tests(rel, repo_root):
    """Return repo-relative POSIX guard test paths for high-risk non-.py changes.

    Only returns targets that exist as regular files inside `repo_root`.
    """
    parts = rel.parts
    posix = rel.as_posix()
    candidates = []

    if len(parts) >= 2 and parts[0] == "config" and rel.suffix == ".json":
        candidates.append("tests/test_config_boundary.py")
    if posix == "pyproject.toml":
        candidates.extend([
            "tests/test_i593_w3_cli_packaging.py",
            "tests/test_boundary.py",
        ])
    if len(parts) >= 3 and parts[:2] == (".github", "workflows") and rel.suffix in (".yml", ".yaml"):
        candidates.extend([
            "tests/test_merge_gate.py",
            "tests/test_ci_pr_plan.py",
            "tests/test_ci_select.py",
            "tests/test_boundary.py",
            "tests/test_i593_w2_ci_speed.py",
            "tests/test_i593_w4_ci_hardening.py",
        ])
    if posix == "catalog/model-info.json" or (len(parts) >= 2 and parts[0] == "catalog" and rel.suffix == ".json"):
        candidates.extend([
            "tests/test_model_lineage.py",
            "tests/test_model_info.py",
        ])
    if posix == ".leakscan-allow":
        candidates.extend([
            "tests/test_leak_scan.py",
            "tests/test_boundary.py",
        ])
    if parts and parts[0] == "skills":
        candidates.append("tests/test_s9_intake_split.py")
    if posix in ("bin/workro", "bin/aro"):
        candidates.extend([
            "tests/test_cli.py",
            "tests/test_aro_cli_alias.py",
            "tests/test_i593_w3_cli_packaging.py",
        ])

    root = Path(os.path.realpath(os.fspath(repo_root)))
    found = []
    seen = set()
    for target in candidates:
        if target in seen:
            continue
        seen.add(target)
        full = root / target
        if full.is_file() and Path(os.path.realpath(full)).is_relative_to(root):
            found.append(target)
    return found


def _bare_basename_eligible(path):
    """Return True if a file's bare basename is specific enough for literal-string matching."""
    name = path.name
    return bool(name) and name not in GENERIC_BASENAMES


def _matched_bare_basenames(tree, bare_refs):
    """Return the set of bare basenames matched inside string literals of `tree`."""
    matched = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if bare_refs.search(node.value):
                matched.update(bare_refs.findall(node.value))
    return matched


def select_tests(paths, *, _ast_cache=None):
    ast_cache = {} if _ast_cache is None else _ast_cache
    cwd = Path.cwd()
    changed = [Path(path) for path in paths]
    selected = set()
    exact_files = set()
    bare_basenames = set()
    modules = set()
    for path in changed:
        selected.update(Path(target) for target in non_py_guard_tests(path, cwd))
        parts = path.parts
        if parts[0] == "tests" and is_test(path):
            selected.add(path)
        elif parts[:2] == ("src", "workro") or parts[0] in {"scripts", "bin", "vendor"}:
            exact_files.add(path.as_posix())
            if _bare_basename_eligible(path):
                bare_basenames.add(path.name)
            if path.suffix == ".py":
                module = path.with_suffix("")
                if module.name == "__init__":
                    module = module.parent
                modules.add(".".join(module.parts[1:] if parts[0] == "src" else module.parts))

    selected.update(Path(test) for test in module_dependents(changed, cwd, _ast_cache=ast_cache))

    if exact_files or bare_basenames:
        module_refs = re.compile(rf"(?<![\w.])(?:{alternatives(modules)})(?![\w-])")
        exact_file_refs = re.compile(rf"(?<![\w.-])(?:{alternatives(exact_files)})(?![\w.-])")
        bare_refs = (
            re.compile(rf"(?<![\w.-])(?:{alternatives(bare_basenames)})(?![\w.-])")
            if bare_basenames
            else None
        )
        bare_hits = {name: set() for name in bare_basenames}
        for test in Path("tests").rglob("*.py"):
            if is_test(test) and test not in selected and test.is_file():
                text, tree = read_test(test, _ast_cache=ast_cache)
                if (
                    any(module_refs.search(name) for name in import_names(tree))
                    or module_refs.search(text)
                    or any(
                        exact_file_refs.search(node.value)
                        for node in ast.walk(tree)
                        if isinstance(node, ast.Constant) and isinstance(node.value, str)
                    )
                ):
                    selected.add(test)
                elif bare_refs is not None:
                    for hit in _matched_bare_basenames(tree, bare_refs):
                        if hit in bare_hits:
                            bare_hits[hit].add(test)
        for hits in bare_hits.values():
            if len(hits) <= BARE_BASENAME_MAX_TESTS:
                selected.update(hits)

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
