"""usage: docstring_reader.py WORKTREE - does the 'verifier input' of record_ci_run have a verifier?"""
import ast, pathlib, sys
root = pathlib.Path(sys.argv[1])
fn = next(n for n in ast.walk(ast.parse((root / "src/workro/plan_check.py").read_text()))
          if isinstance(n, ast.FunctionDef) and n.name == "record_ci_run")
inside = set(range(fn.lineno, fn.end_lineno + 1))
readers = []
files = [p for d in ("src", "bin", "scripts") for p in (root / d).rglob("*")
         if p.is_file() and "__pycache__" not in p.parts]
for p in sorted(files):
    try:
        tree = ast.parse(p.read_text())
    except (SyntaxError, UnicodeDecodeError, ValueError):
        if b"ci_run_map" in p.read_bytes():
            readers.append(p.relative_to(root).as_posix())
        continue
    for n in ast.walk(tree):
        if isinstance(n, ast.Constant) and n.value == "ci_run_map" and not (p.name == "plan_check.py" and n.lineno in inside):
            readers.append("%s:%d" % (p.relative_to(root).as_posix(), n.lineno))
print("docstring:", ast.get_docstring(fn))
print("code that reads ci_run_map outside record_ci_run:", readers or "NONE")
sys.exit(1 if "verifier input" in ast.get_docstring(fn) and not readers else 0)
