"""Run scripts in workflow files, as GitHub hands them to the shell."""

from __future__ import annotations

import re
import subprocess
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
_GITHUB_WORD = "GITHUBEXPR"
_EXPR = re.compile(r"\$\{\{.*?\}\}", re.DOTALL)
_KEY = re.compile(r"^(?P<prefix>[ \t]*(?:-[ \t]+)?)(?P<key>[A-Za-z0-9_-]+):(?P<rest>.*)$")
_HEADER = re.compile(r"^([|>](?:[+-][1-9]?|[1-9][+-]?)?)[ \t]*(?:#.*)?$")
_RUN_ENTRY = re.compile(r"^[ \t]*(?:-[ \t]+)?run[ \t]*:")
_BLOCK_START = re.compile(
    r"^[ \t]*(?:-[ \t]+)?[A-Za-z0-9_-]+[ \t]*:[ \t]*[|>]"
    r"(?:[+-][1-9]?|[1-9][+-]?)?[ \t]*(?:#.*)?$"
)
_ESCAPES = {
    "0": "\0", "a": "\a", "b": "\b", "t": "\t", "n": "\n", "v": "\v",
    "f": "\f", "r": "\r", "e": "\x1b", " ": " ", '"': '"', "/": "/", "\\": "\\",
}
_OLD_CLOSED_LINE = (
    '        run: echo "PR #${{ github.event.pull_request.number }} '
    'closed; in-flight CI cancelled via concurrency group."'
)


class RunParseError(Exception):
    """A run scalar this reader will not guess at."""


class RunText:
    def __init__(self, line: int, text: str) -> None:
        self.line = line
        self.text = text


def _fail(filename: str, line: int) -> None:
    raise RunParseError(f"{filename}:{line}: unknown run scalar")


def _classify(rest: str) -> tuple:
    value = rest[1:] if rest.startswith((" ", "\t")) else rest
    stripped = value.lstrip(" \t")
    if not stripped or stripped.startswith("#"):
        return "plain", ""
    if stripped[0] in "\"'":
        return "quoted", stripped
    header = _HEADER.match(stripped)
    if header:
        token = header.group(1)
        return ("literal" if token.startswith("|") else "folded"), token
    if stripped[0] in "|>[{!&*%@`?":
        return "unknown", stripped
    return "plain", stripped


def _comment_tail(tail: str, filename: str, line: int) -> None:
    rest = tail.strip()
    if rest and not rest.startswith("#"):
        _fail(filename, line)


def _unquote(payload: str, filename: str, line: int) -> str:
    quote = payload[0]
    if quote not in "\"'":
        _fail(filename, line)
    out = []
    pos = 1
    while pos < len(payload):
        char = payload[pos]
        if quote == "'" and char == "'":
            if pos + 1 < len(payload) and payload[pos + 1] == "'":
                out.append("'")
                pos += 2
                continue
            _comment_tail(payload[pos + 1 :], filename, line)
            return "".join(out)
        if quote == '"' and char == '"':
            _comment_tail(payload[pos + 1 :], filename, line)
            return "".join(out)
        if quote == '"' and char == "\\":
            if pos + 1 >= len(payload) or payload[pos + 1] not in _ESCAPES:
                _fail(filename, line)
            out.append(_ESCAPES[payload[pos + 1]])
            pos += 2
            continue
        out.append(char)
        pos += 1
    _fail(filename, line)
    return ""


def _plain(payload: str) -> str:
    return re.split(r"[ \t]+#", payload, maxsplit=1)[0].strip()


def _indent(raw: str, filename: str, line: int) -> int:
    width = 0
    for char in raw:
        if char == " ":
            width += 1
        elif char == "\t":
            _fail(filename, line)
        else:
            break
    return width


def _read_block(lines: list, index: int, parent: int, token: str, filename: str, line: int) -> tuple:
    rest = token[1:]
    chomp = ""
    explicit = None
    pos = 0
    if pos < len(rest) and rest[pos] in "+-":
        chomp = rest[pos]
        pos += 1
    if pos < len(rest) and rest[pos].isdigit():
        explicit = int(rest[pos])
        pos += 1
    if pos < len(rest) and rest[pos] in "+-" and not chomp:
        chomp = rest[pos]
        pos += 1
    if pos != len(rest):
        _fail(filename, line)
    content_at = parent + explicit if explicit else None
    body = []
    cursor = index + 1
    while cursor < len(lines):
        raw = lines[cursor]
        if not raw.strip():
            body.append("")
            cursor += 1
            continue
        indent = _indent(raw, filename, line)
        if indent <= parent:
            break
        if content_at is None:
            content_at = indent
        if indent < content_at:
            _fail(filename, cursor + 1)
        body.append(raw[content_at:])
        cursor += 1
    text = "\n".join(body)
    if chomp == "-":
        text = text.rstrip("\n")
    elif chomp == "+":
        if text and not text.endswith("\n"):
            text += "\n"
    elif text:
        text = text.rstrip("\n") + "\n"
    return text, cursor


def _continues(lines: list, index: int, parent: int) -> bool:
    cursor = index + 1
    while cursor < len(lines) and not lines[cursor].strip():
        cursor += 1
    if cursor >= len(lines):
        return False
    raw = lines[cursor]
    indent = 0
    for char in raw:
        if char == " ":
            indent += 1
        elif char == "\t":
            return True
        else:
            break
    if raw[indent:indent + 1] == "#":
        return False
    return indent > parent


def parse_runs(text: str, filename: str) -> list:
    lines = text.splitlines()
    found = []
    index = 0
    while index < len(lines):
        match = _KEY.match(lines[index])
        if match is None:
            index += 1
            continue
        line = index + 1
        prefix = match.group("prefix")
        key = match.group("key")
        if "\t" in prefix:
            if key == "run":
                _fail(filename, line)
            index += 1
            continue
        parent = len(prefix)
        kind, payload = _classify(match.group("rest"))
        if kind in {"literal", "folded"} and key != "run":
            _, index = _read_block(lines, index, parent, payload, filename, line)
            continue
        if key != "run":
            index += 1
            continue
        if kind == "literal":
            script, index = _read_block(lines, index, parent, payload, filename, line)
        elif kind == "quoted":
            script = _unquote(payload, filename, line)
            index += 1
        elif kind == "plain":
            if _continues(lines, index, parent):
                _fail(filename, line)
            script = _plain(payload)
            index += 1
        else:
            _fail(filename, line)
        found.append(RunText(line, script))
    return found


def count_run_entries(text: str) -> int:
    lines = text.splitlines()
    count = 0
    index = 0
    while index < len(lines):
        line = lines[index]
        if _RUN_ENTRY.match(line):
            count += 1
        if _BLOCK_START.match(line):
            parent = len(line) - len(line.lstrip(" "))
            index += 1
            while index < len(lines):
                nxt = lines[index]
                if nxt.strip() and (len(nxt) - len(nxt.lstrip(" "))) <= parent:
                    break
                index += 1
            continue
        index += 1
    return count


def shell_ok(script: str) -> bool:
    if not script.strip():
        return False
    result = subprocess.run(
        ["bash", "-n"],
        input=_EXPR.sub(_GITHUB_WORD, script),
        text=True,
        capture_output=True,
        timeout=30,
    )
    return result.returncode == 0


class WorkflowRunTextTests(unittest.TestCase):
    def test_a_present_workflow_run_texts_parse(self) -> None:
        paths = sorted(
            path for path in WORKFLOWS.iterdir()
            if path.is_file() and path.suffix in {".yml", ".yaml"}
        )
        self.assertTrue(paths)
        total = 0
        for path in paths:
            raw = path.read_text(encoding="utf-8")
            found = parse_runs(raw, path.name)
            total += len(found)
            self.assertEqual(len(found), count_run_entries(raw), path.name)
            for item in found:
                with self.subTest(file=path.name, line=item.line):
                    self.assertTrue(item.text.strip(), "empty run text")
                    self.assertTrue(shell_ok(item.text), item.text)
        self.assertGreater(total, 0)

    def test_b_old_closed_line_is_broken(self) -> None:
        found = parse_runs(_OLD_CLOSED_LINE + "\n", "ci-closed.yml")
        self.assertEqual(len(found), count_run_entries(_OLD_CLOSED_LINE + "\n"))
        self.assertEqual(found[0].text, 'echo "PR')
        self.assertFalse(shell_ok(found[0].text))

    def test_c_known_scalars_pass_and_unknown_names_its_line(self) -> None:
        quoted = "run: \"echo 'a # b'\"\n"
        block = "run: |\n  # comment line\n  cat <<'EOF'\n  hello # data\n  EOF\n"
        plain = "run: echo plain\n"
        expected = {
            "quoted.yml": "echo 'a # b'",
            "block.yml": "# comment line\ncat <<'EOF'\nhello # data\nEOF\n",
            "plain.yml": "echo plain",
        }
        for name, snippet in (("quoted.yml", quoted), ("block.yml", block), ("plain.yml", plain)):
            found = parse_runs(snippet, name)
            self.assertEqual(len(found), 1, name)
            self.assertEqual(len(found), count_run_entries(snippet), name)
            self.assertEqual(found[0].text, expected[name])
            self.assertTrue(found[0].text.strip(), name)
            self.assertTrue(shell_ok(found[0].text), found[0].text)
        expr = parse_runs('run: "echo ${{ ` }}"\n', "expr.yml")[0].text
        self.assertEqual(expr, "echo ${{ ` }}")
        bare = subprocess.run(["bash", "-n"], input=expr, text=True, capture_output=True, timeout=30)
        self.assertNotEqual(bare.returncode, 0)
        self.assertEqual(_EXPR.sub(_GITHUB_WORD, expr), "echo GITHUBEXPR")
        self.assertTrue(_GITHUB_WORD.isidentifier())
        self.assertTrue(shell_ok(expr))
        with self.assertRaises(RunParseError) as folded:
            parse_runs("# keep\nrun: >\n  echo folded\n", "folded.yml")
        self.assertEqual(str(folded.exception), "folded.yml:2: unknown run scalar")
        with self.assertRaises(RunParseError) as flow:
            parse_runs("run: {echo: hi}\n", "flow.yml")
        self.assertEqual(str(flow.exception), "flow.yml:1: unknown run scalar")

    def test_d_closed_run_is_true_without_expression(self) -> None:
        raw = (WORKFLOWS / "ci-closed.yml").read_text(encoding="utf-8")
        self.assertIn("name: Cancel superseded PR CI run", raw)
        self.assertIn("types: [closed]", raw)
        self.assertIn("contents: read", raw)
        self.assertIn("cancel-in-progress: true", raw)
        self.assertIn("format('ci-pr-{0}', github.event.pull_request.number)", raw)
        found = parse_runs(raw, "ci-closed.yml")
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].text, "true")
        self.assertNotIn("${{", found[0].text)
        self.assertNotIn("#", found[0].text)
