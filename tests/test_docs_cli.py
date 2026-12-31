"""Guard that CLI subcommands and long flags in product-bot docs match real parsers."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import importlib.machinery
import importlib.util
import os
from pathlib import Path
import re
import sys
import tempfile
from typing import Dict, FrozenSet, Iterable, List, Optional, Sequence, Tuple
import unittest
from unittest.mock import patch

from workro import cli


REPO_ROOT = Path(os.path.realpath(__file__)).resolve().parent.parent
DOCS_DIR = REPO_ROOT / "docs"
BIN_WORKRO_RUN = REPO_ROOT / "bin" / "workro-run"

CHECKED_DOCS: Tuple[str, ...] = (
    "quickstart.md",
    "product-bot-contract.md",
)
EXCLUDED_DOCS: FrozenSet[str] = frozenset({"operator-guide.md"})

_NON_CLI_FENCE_LANGS: FrozenSet[str] = frozenset(
    {
        "json",
        "jsonc",
        "yaml",
        "yml",
        "toml",
        "xml",
        "html",
        "css",
        "sql",
        "csv",
        "mermaid",
    }
)

_FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})([^\n]*)$")
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_LONG_FLAG_RE = re.compile(r"(?<![A-Za-z0-9-])--[A-Za-z0-9][A-Za-z0-9_-]*")
_SUBCOMMAND_TOKEN_RE = re.compile(r"^[a-z][a-z0-9-]*$")
_FLOW_ARROW_RE = re.compile(r"(?:→|->)")
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_WORKRO_INLINE_RE = re.compile(r"^workro\s+[a-z][a-z0-9-]*(?:\s|$)")


class _CapturedParser(Exception):
    """Sentinel raised by patched parse_args to capture a live ArgumentParser."""

    def __init__(self, parser: argparse.ArgumentParser) -> None:
        super().__init__("captured parser")
        self.parser = parser


@dataclass(frozen=True)
class CliSpec:
    """Real CLI surface extracted from live argparse parsers."""

    workro_top_flags: FrozenSet[str]
    workro_top_value_flags: FrozenSet[str]
    workro_subcommands: Dict[str, FrozenSet[str]]
    workro_subcommand_value_flags: Dict[str, FrozenSet[str]]
    workro_run_flags: FrozenSet[str]
    workro_run_value_flags: FrozenSet[str]

    @property
    def all_known_long_flags(self) -> FrozenSet[str]:
        flags = set(self.workro_top_flags) | set(self.workro_run_flags)
        for sub_flags in self.workro_subcommands.values():
            flags.update(sub_flags)
        return frozenset(flags)


@dataclass(frozen=True)
class FencedBlock:
    """A Markdown fenced code block with 1-based line numbers."""

    info: str
    start_line: int
    lines: Tuple[Tuple[int, str], ...]


@dataclass(frozen=True)
class DocCliRef:
    """A single CLI subcommand or long-flag reference extracted from a doc."""

    doc: str
    line: int
    kind: str  # "subcommand", "workro_top_flag", "subcommand_flag", "workro_run_flag", "comment_flag"
    target: str  # "workro", subcommand name, "bin/workro-run", or "any"
    value: str
    raw_line: str


def _action_takes_value(action: argparse.Action) -> bool:
    return action.nargs != 0


def _collect_parser_flags(parser: argparse.ArgumentParser) -> Tuple[FrozenSet[str], FrozenSet[str]]:
    long_flags = set()
    value_flags = set()
    for action in parser._actions:
        if not action.option_strings:
            continue
        takes_value = _action_takes_value(action)
        for opt in action.option_strings:
            if opt.startswith("--"):
                long_flags.add(opt)
            if takes_value:
                value_flags.add(opt)
    return frozenset(long_flags), frozenset(value_flags)


def build_workro_cli_parser() -> argparse.ArgumentParser:
    """Build and capture the real ArgumentParser from src/workro/cli.py in-process."""

    def _capture(self: argparse.ArgumentParser, args: Optional[Sequence[str]] = None, namespace: object = None) -> object:
        raise _CapturedParser(self)

    with patch.object(cli._JsonArgumentParser, "parse_args", _capture):
        try:
            cli.main([])
        except _CapturedParser as caught:
            return caught.parser
    raise AssertionError("src/workro/cli.py did not invoke parse_args")


def build_workro_run_parser(script_path: Path = BIN_WORKRO_RUN) -> argparse.ArgumentParser:
    """Load bin/workro-run in-process and capture its real ArgumentParser."""
    saved_sys_path = list(sys.path)
    module_name = "_workro_docs_cli_workro_run"
    try:
        loader = importlib.machinery.SourceFileLoader(module_name, str(script_path))
        spec = importlib.util.spec_from_loader(module_name, loader)
        if spec is None:
            raise AssertionError(f"cannot create module spec for {script_path}")
        module = importlib.util.module_from_spec(spec)
        loader.exec_module(module)
    finally:
        sys.path[:] = saved_sys_path
        sys.modules.pop(module_name, None)

    def _capture(self: argparse.ArgumentParser, args: Optional[Sequence[str]] = None, namespace: object = None) -> object:
        raise _CapturedParser(self)

    with patch.object(argparse.ArgumentParser, "parse_args", _capture):
        try:
            module.main([])
        except _CapturedParser as caught:
            return caught.parser
    raise AssertionError(f"{script_path} did not invoke parse_args")


def load_cli_spec(script_path: Path = BIN_WORKRO_RUN) -> CliSpec:
    """Extract subcommands and long flags from the live cli.py and bin/workro-run parsers."""
    workro_parser = build_workro_cli_parser()
    workro_run_parser = build_workro_run_parser(script_path=script_path)

    top_flags, top_value_flags = _collect_parser_flags(workro_parser)
    subcommands: Dict[str, FrozenSet[str]] = {}
    subcommand_value_flags: Dict[str, FrozenSet[str]] = {}
    for action in workro_parser._actions:
        if isinstance(action, argparse._SubParsersAction) and isinstance(action.choices, dict):
            for name, subparser in action.choices.items():
                sub_long, sub_val = _collect_parser_flags(subparser)
                subcommands[str(name)] = sub_long
                subcommand_value_flags[str(name)] = sub_val

    run_flags, run_value_flags = _collect_parser_flags(workro_run_parser)
    return CliSpec(
        workro_top_flags=top_flags,
        workro_top_value_flags=top_value_flags,
        workro_subcommands=subcommands,
        workro_subcommand_value_flags=subcommand_value_flags,
        workro_run_flags=run_flags,
        workro_run_value_flags=run_value_flags,
    )


def extract_fenced_blocks(text: str) -> List[FencedBlock]:
    """Extract all Markdown fenced code blocks with 1-based line numbers."""
    blocks: List[FencedBlock] = []
    open_char: Optional[str] = None
    open_len = 0
    open_info = ""
    open_line = 0
    body: List[Tuple[int, str]] = []

    for line_no, raw_line in enumerate(text.splitlines(), 1):
        if open_char is None:
            match = _FENCE_OPEN_RE.match(raw_line)
            if not match:
                continue
            fence, rest = match.group(1), match.group(2)
            if fence[0] == "`" and "`" in rest:
                continue
            open_char = fence[0]
            open_len = len(fence)
            stripped_rest = rest.strip()
            open_info = stripped_rest.split()[0].lower() if stripped_rest else ""
            open_line = line_no
            body = []
        else:
            close_re = re.compile(rf"^ {{0,3}}{re.escape(open_char)}{{{open_len},}}[ \t]*$")
            if close_re.match(raw_line):
                blocks.append(FencedBlock(info=open_info, start_line=open_line, lines=tuple(body)))
                open_char = None
                open_len = 0
                open_info = ""
                open_line = 0
                body = []
            else:
                body.append((line_no, raw_line))

    if open_char is not None:
        blocks.append(FencedBlock(info=open_info, start_line=open_line, lines=tuple(body)))
    return blocks


def _group_logical_lines(
    lines: Sequence[Tuple[int, str]],
) -> List[List[Tuple[int, str]]]:
    """Group backslash-continued physical lines into logical command units."""
    groups: List[List[Tuple[int, str]]] = []
    current: List[Tuple[int, str]] = []
    for line_no, raw in lines:
        stripped = raw.strip()
        if not current:
            if not stripped:
                continue
            if stripped.startswith("#"):
                groups.append([(line_no, raw)])
                continue
        if raw.rstrip().endswith("\\") and not raw.rstrip().endswith("\\\\"):
            current.append((line_no, raw.rstrip()[:-1]))
        else:
            current.append((line_no, raw))
            groups.append(current)
            current = []
    if current:
        groups.append(current)
    return groups


def _tokenize_shell_group(
    group: Sequence[Tuple[int, str]],
) -> Tuple[List[List[Tuple[str, int, str]]], List[Tuple[int, str]]]:
    """Tokenize a logical shell command group into commands and inline comments.

    Each command is a list of (token_text, line_no, raw_line) tuples.
    """
    commands: List[List[Tuple[str, int, str]]] = []
    comments: List[Tuple[int, str]] = []
    current_cmd: List[Tuple[str, int, str]] = []
    buf: List[str] = []
    tok_line: Optional[int] = None
    tok_raw = ""
    in_single = False
    in_double = False

    def flush_token() -> None:
        nonlocal tok_line, tok_raw
        if tok_line is not None:
            current_cmd.append(("".join(buf), tok_line, tok_raw))
            buf.clear()
            tok_line = None
            tok_raw = ""

    def flush_cmd() -> None:
        flush_token()
        if current_cmd:
            commands.append(list(current_cmd))
            current_cmd.clear()

    for line_no, segment in group:
        i = 0
        n = len(segment)
        while i < n:
            ch = segment[i]
            if in_single:
                if ch == "'":
                    in_single = False
                else:
                    buf.append(ch)
                i += 1
                continue
            if in_double:
                if ch == "\\" and i + 1 < n and segment[i + 1] in ('"', "\\", "$", "`"):
                    buf.append(segment[i + 1])
                    i += 2
                    continue
                if ch == '"':
                    in_double = False
                else:
                    buf.append(ch)
                i += 1
                continue
            if ch in (" ", "\t"):
                flush_token()
                i += 1
                continue
            if ch == "#" and tok_line is None:
                comments.append((line_no, segment[i:]))
                break
            if ch in (";", "|", "&"):
                if ch in ("|", "&") and i + 1 < n and segment[i + 1] == ch:
                    i += 2
                else:
                    i += 1
                flush_cmd()
                continue
            if ch == "'":
                if tok_line is None:
                    tok_line = line_no
                    tok_raw = segment
                in_single = True
                i += 1
                continue
            if ch == '"':
                if tok_line is None:
                    tok_line = line_no
                    tok_raw = segment
                in_double = True
                i += 1
                continue
            if ch == "\\" and i + 1 < n:
                if tok_line is None:
                    tok_line = line_no
                    tok_raw = segment
                buf.append(segment[i + 1])
                i += 2
                continue
            if tok_line is None:
                tok_line = line_no
                tok_raw = segment
            buf.append(ch)
            i += 1
        if not in_single and not in_double:
            flush_token()

    flush_cmd()
    return commands, comments


def _identify_program(
    tokens: Sequence[Tuple[str, int, str]],
) -> Tuple[Optional[str], int]:
    """Identify workro or bin/workro-run invocation and return (program, next_index)."""
    idx = 0
    while idx < len(tokens):
        word = tokens[idx][0]
        if word == "$":
            idx += 1
            continue
        if _ENV_ASSIGN_RE.match(word):
            idx += 1
            continue
        if word == "env":
            idx += 1
            continue
        break
    if idx >= len(tokens):
        return None, idx

    exe = tokens[idx][0]
    base = exe.rsplit("/", 1)[-1]
    if base == "workro":
        return "workro", idx + 1
    if base == "workro-run":
        return "bin/workro-run", idx + 1
    if base in ("python", "python3"):
        scan = idx + 1
        while scan < len(tokens):
            arg = tokens[scan][0]
            if arg == "-m" and scan + 1 < len(tokens) and tokens[scan + 1][0] == "workro":
                return "workro", scan + 2
            if arg.startswith("-") and arg != "-m":
                scan += 1
                continue
            if arg.rsplit("/", 1)[-1] == "workro-run":
                return "bin/workro-run", scan + 1
            break
    return None, idx


def _extract_flow_refs(doc: str, line_no: int, raw_line: str) -> List[DocCliRef]:
    """Extract workro subcommands and long flags from arrow-separated flow lines."""
    refs: List[DocCliRef] = []
    for stage in _FLOW_ARROW_RE.split(raw_line):
        cleaned_stage = stage.strip()
        if cleaned_stage.startswith("(") and cleaned_stage.endswith(")"):
            cleaned_stage = cleaned_stage[1:-1].strip()
        if not cleaned_stage:
            continue
        for branch in cleaned_stage.split("/"):
            item = branch.strip().strip("()")
            if not item:
                continue
            parts = item.split()
            subcmd: Optional[str] = None
            for part in parts:
                if part.startswith("--") and len(part) > 2:
                    flag = part.split("=", 1)[0]
                    refs.append(
                        DocCliRef(
                            doc=doc,
                            line=line_no,
                            kind="subcommand_flag" if subcmd else "workro_top_flag",
                            target=subcmd or "workro",
                            value=flag,
                            raw_line=raw_line,
                        )
                    )
                elif subcmd is None and _SUBCOMMAND_TOKEN_RE.match(part):
                    subcmd = part
                    refs.append(
                        DocCliRef(
                            doc=doc,
                            line=line_no,
                            kind="subcommand",
                            target="workro",
                            value=part,
                            raw_line=raw_line,
                        )
                    )
    return refs


def _next_is_value_token(tokens: Sequence[Tuple[str, int, str]], idx: int) -> bool:
    return idx + 1 < len(tokens) and not tokens[idx + 1][0].startswith("--")


def _extract_workro_invocation_refs(
    doc: str,
    tokens: Sequence[Tuple[str, int, str]],
    start_idx: int,
    spec: CliSpec,
) -> List[DocCliRef]:
    refs: List[DocCliRef] = []
    subcmd: Optional[str] = None
    i = start_idx
    while i < len(tokens):
        tok, line_no, raw_line = tokens[i]
        if tok == "--":
            break
        if subcmd is None:
            if tok.startswith("--") and len(tok) > 2:
                flag, has_eq, _ = tok.partition("=")
                refs.append(
                    DocCliRef(
                        doc=doc,
                        line=line_no,
                        kind="workro_top_flag",
                        target="workro",
                        value=flag,
                        raw_line=raw_line,
                    )
                )
                if not has_eq and flag in spec.workro_top_value_flags and _next_is_value_token(tokens, i):
                    i += 2
                    continue
                i += 1
                continue
            if tok.startswith("-") and len(tok) > 1:
                if tok in spec.workro_top_value_flags and _next_is_value_token(tokens, i):
                    i += 2
                    continue
                i += 1
                continue
            subcmd = tok
            refs.append(
                DocCliRef(
                    doc=doc,
                    line=line_no,
                    kind="subcommand",
                    target="workro",
                    value=subcmd,
                    raw_line=raw_line,
                )
            )
            i += 1
            continue

        value_flags = spec.workro_subcommand_value_flags.get(subcmd, frozenset())
        if tok.startswith("--") and len(tok) > 2:
            flag, has_eq, _ = tok.partition("=")
            refs.append(
                DocCliRef(
                    doc=doc,
                    line=line_no,
                    kind="subcommand_flag",
                    target=subcmd,
                    value=flag,
                    raw_line=raw_line,
                )
            )
            if not has_eq and flag in value_flags and _next_is_value_token(tokens, i):
                i += 2
                continue
            i += 1
            continue
        if tok.startswith("-") and len(tok) > 1 and tok in value_flags and _next_is_value_token(tokens, i):
            i += 2
            continue
        i += 1
    return refs


def _extract_workro_run_invocation_refs(
    doc: str,
    tokens: Sequence[Tuple[str, int, str]],
    start_idx: int,
    spec: CliSpec,
) -> List[DocCliRef]:
    refs: List[DocCliRef] = []
    i = start_idx
    while i < len(tokens):
        tok, line_no, raw_line = tokens[i]
        if tok == "--":
            break
        if tok.startswith("--") and len(tok) > 2:
            flag, has_eq, _ = tok.partition("=")
            refs.append(
                DocCliRef(
                    doc=doc,
                    line=line_no,
                    kind="workro_run_flag",
                    target="bin/workro-run",
                    value=flag,
                    raw_line=raw_line,
                )
            )
            if not has_eq and flag in spec.workro_run_value_flags and _next_is_value_token(tokens, i):
                i += 2
                continue
            i += 1
            continue
        if tok.startswith("-") and len(tok) > 1 and tok in spec.workro_run_value_flags and _next_is_value_token(tokens, i):
            i += 2
            continue
        i += 1
    return refs


def extract_doc_cli_refs(doc_name: str, text: str, spec: CliSpec) -> List[DocCliRef]:
    """Extract every workro subcommand and long flag from fenced code blocks in a doc."""
    refs: List[DocCliRef] = []
    for block in extract_fenced_blocks(text):
        if block.info in _NON_CLI_FENCE_LANGS:
            continue
        for group in _group_logical_lines(block.lines):
            if len(group) == 1:
                line_no, raw_line = group[0]
                stripped = raw_line.strip()
                if stripped.startswith("#"):
                    for flag in _LONG_FLAG_RE.findall(stripped):
                        refs.append(
                            DocCliRef(
                                doc=doc_name,
                                line=line_no,
                                kind="comment_flag",
                                target="any",
                                value=flag,
                                raw_line=raw_line,
                            )
                        )
                    continue
                if _FLOW_ARROW_RE.search(stripped):
                    toks, _ = _tokenize_shell_group(group)
                    prog = _identify_program(toks[0])[0] if toks else None
                    if prog is None:
                        refs.extend(_extract_flow_refs(doc_name, line_no, raw_line))
                        continue

            commands, inline_comments = _tokenize_shell_group(group)
            for cmd_tokens in commands:
                prog, next_idx = _identify_program(cmd_tokens)
                if prog == "workro":
                    refs.extend(_extract_workro_invocation_refs(doc_name, cmd_tokens, next_idx, spec))
                elif prog == "bin/workro-run":
                    refs.extend(_extract_workro_run_invocation_refs(doc_name, cmd_tokens, next_idx, spec))
            for c_line, c_text in inline_comments:
                for flag in _LONG_FLAG_RE.findall(c_text):
                    refs.append(
                        DocCliRef(
                            doc=doc_name,
                            line=c_line,
                            kind="comment_flag",
                            target="any",
                            value=flag,
                            raw_line=c_text,
                        )
                    )
    return refs


def extract_inline_workro_refs(doc_name: str, text: str, spec: CliSpec) -> List[DocCliRef]:
    """Inline spans that start with `workro` plus a subcommand token. Other spans are ignored."""
    hidden = {line_no for block in extract_fenced_blocks(text) for line_no, _raw in block.lines}
    refs: List[DocCliRef] = []
    for line_no, line in enumerate(text.splitlines(), 1):
        if line_no in hidden:
            continue
        for match in _INLINE_CODE_RE.finditer(line):
            span = match.group(1).strip()
            if _WORKRO_INLINE_RE.match(span) is None:
                continue
            commands, _comments = _tokenize_shell_group([(line_no, span)])
            for tokens in commands:
                prog, nxt = _identify_program(tokens)
                if prog == "workro" and nxt < len(tokens) and _SUBCOMMAND_TOKEN_RE.match(tokens[nxt][0]):
                    refs.extend(_extract_workro_invocation_refs(doc_name, tokens, nxt, spec))
    return refs


_WORKRO_CLI_INLINE_RE = re.compile(r"^(?:workro\s+(?:--?[A-Za-z0-9]|[a-z][a-z0-9-]*)|(?:bin/)?workro-run\s+--?[A-Za-z0-9])")


def extract_inline_cli_refs(doc_name: str, text: str, spec: CliSpec) -> List[DocCliRef]:
    """Extract inline `workro ...` (including top-level flags) and `bin/workro-run ...` spans."""
    hidden = {line_no for block in extract_fenced_blocks(text) for line_no, _raw in block.lines}
    refs: List[DocCliRef] = []
    for line_no, line in enumerate(text.splitlines(), 1):
        if line_no in hidden:
            continue
        for match in _INLINE_CODE_RE.finditer(line):
            span = match.group(1).strip()
            if _WORKRO_CLI_INLINE_RE.match(span) is None:
                continue
            commands, _comments = _tokenize_shell_group([(line_no, span)])
            for tokens in commands:
                prog, nxt = _identify_program(tokens)
                if prog == "workro" and nxt < len(tokens):
                    refs.extend(_extract_workro_invocation_refs(doc_name, tokens, nxt, spec))
                elif prog == "bin/workro-run" and nxt < len(tokens):
                    refs.extend(_extract_workro_run_invocation_refs(doc_name, tokens, nxt, spec))
    return refs


def iter_all_cli_docs(repo_root: Path = REPO_ROOT) -> List[Path]:
    """Return sorted Markdown files across README.md, live-board README, docs/**, and skills/**."""
    found: List[Path] = []
    for single in ("README.md", "scripts/live-board/README.md"):
        candidate = repo_root / single
        if candidate.is_file():
            found.append(candidate)
    for subdir in ("docs", "skills"):
        base = repo_root / subdir
        if base.is_dir():
            found.extend(p for p in base.rglob("*.md") if p.is_file())
    return sorted(found, key=lambda p: p.relative_to(repo_root).as_posix())


def validate_all_docs_cli(repo_root: Path, spec: CliSpec) -> Tuple[List[DocCliRef], List[str]]:
    """Validate fenced and inline workro / bin/workro-run CLI parity across all docs and skills."""
    all_refs: List[DocCliRef] = []
    all_errors: List[str] = []
    for doc_path in iter_all_cli_docs(repo_root):
        rel = doc_path.relative_to(repo_root).as_posix()
        text = doc_path.read_text(encoding="utf-8")
        refs = extract_doc_cli_refs(rel, text, spec) + extract_inline_cli_refs(rel, text, spec)
        all_refs.extend(refs)
        all_errors.extend(validate_doc_cli_refs(refs, spec))
    return all_refs, all_errors


def extract_readme_cli_refs(text: str, spec: CliSpec) -> List[DocCliRef]:
    """Fenced blocks plus inline workro invocations from the repository-root README."""
    return extract_doc_cli_refs("README.md", text, spec) + extract_inline_workro_refs("README.md", text, spec)


def validate_doc_cli_refs(refs: Iterable[DocCliRef], spec: CliSpec) -> List[str]:
    """Return human-readable mismatch messages for any extracted CLI reference not in spec."""
    errors: List[str] = []
    all_flags = spec.all_known_long_flags
    for ref in refs:
        loc = f"{ref.doc}:{ref.line}"
        if ref.kind == "subcommand":
            if ref.value not in spec.workro_subcommands:
                errors.append(f"{loc}: unknown workro subcommand {ref.value!r}")
        elif ref.kind == "workro_top_flag":
            if ref.value not in spec.workro_top_flags:
                errors.append(f"{loc}: unknown workro top-level flag {ref.value!r}")
        elif ref.kind == "subcommand_flag":
            allowed = spec.workro_subcommands.get(ref.target)
            if allowed is None:
                errors.append(f"{loc}: flag {ref.value!r} on unknown workro subcommand {ref.target!r}")
            elif ref.value not in allowed:
                errors.append(f"{loc}: unknown flag {ref.value!r} for 'workro {ref.target}'")
        elif ref.kind == "workro_run_flag":
            if ref.value not in spec.workro_run_flags:
                errors.append(f"{loc}: unknown flag {ref.value!r} for 'bin/workro-run'")
        elif ref.kind == "comment_flag":
            if ref.value not in all_flags:
                errors.append(f"{loc}: unknown long flag {ref.value!r} in fenced comment")
        else:
            errors.append(f"{loc}: unhandled reference kind {ref.kind!r}")
    return errors


def validate_checked_docs(docs_dir: Path, spec: CliSpec) -> Tuple[List[DocCliRef], List[str]]:
    """Validate only CHECKED_DOCS under docs_dir (excluding docs/operator-guide.md)."""
    all_refs: List[DocCliRef] = []
    all_errors: List[str] = []
    for doc_name in CHECKED_DOCS:
        doc_path = docs_dir / doc_name
        text = doc_path.read_text(encoding="utf-8")
        refs = extract_doc_cli_refs(f"docs/{doc_name}", text, spec)
        all_refs.extend(refs)
        all_errors.extend(validate_doc_cli_refs(refs, spec))
    return all_refs, all_errors


class DocsCliParserBuildTests(unittest.TestCase):
    """Verify in-process parser extraction from src/workro/cli.py and bin/workro-run."""

    def test_in_process_parsers_expose_real_subcommands_and_flags(self) -> None:
        path_before = list(sys.path)
        spec = load_cli_spec()
        self.assertEqual(sys.path, path_before)

        self.assertIn("--state-dir", spec.workro_top_flags)
        self.assertIn("--state-dir", spec.workro_top_value_flags)
        for expected_sub in (
            "intake-handover",
            "plan",
            "next",
            "route",
            "dispatch",
            "report",
            "collect",
            "accept",
            "open-pr",
            "status",
            "reconcile",
        ):
            self.assertIn(expected_sub, spec.workro_subcommands)

        self.assertIn("--spec-file", spec.workro_subcommands["dispatch"])
        self.assertIn("--file", spec.workro_subcommands["report"])
        self.assertIn("--title", spec.workro_subcommands["open-pr"])
        self.assertIn("--base", spec.workro_subcommands["open-pr"])
        self.assertNotIn("export", spec.workro_subcommands)
        self.assertNotIn("bench-report", spec.workro_subcommands)

        for expected_flag in (
            "--task-spec",
            "--task-file",
            "--repo",
            "--allowed-file",
            "--verify",
            "--data-level",
            "--title",
            "--config-dir",
            "--state-dir",
            "--risk",
            "--run-id",
            "--base-branch",
            "--base-sha",
            "--plan-file",
            "--poll-interval",
            "--timeout",
            "--retry-failed",
            "--no-rework",
            "--scope-check-off",
        ):
            self.assertIn(expected_flag, spec.workro_run_flags)

        self.assertIn("--task-file", spec.workro_run_value_flags)
        self.assertNotIn("--no-rework", spec.workro_run_value_flags)


class DocsCliContractTests(unittest.TestCase):
    """Verify fenced CLI commands and long flags in checked docs match real parsers."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.spec = load_cli_spec()

    def test_checked_doc_scope_excludes_operator_guide(self) -> None:
        self.assertEqual(CHECKED_DOCS, ("quickstart.md", "product-bot-contract.md"))
        self.assertIn("operator-guide.md", EXCLUDED_DOCS)
        self.assertFalse(set(CHECKED_DOCS) & EXCLUDED_DOCS)

    def test_quickstart_fenced_blocks_match_real_cli(self) -> None:
        text = (DOCS_DIR / "quickstart.md").read_text(encoding="utf-8")
        refs = extract_doc_cli_refs("docs/quickstart.md", text, self.spec)

        subcommands = {r.value for r in refs if r.kind == "subcommand"}
        top_flags = {r.value for r in refs if r.kind == "workro_top_flag"}
        run_flags = {r.value for r in refs if r.kind == "workro_run_flag"}
        comment_flags = {r.value for r in refs if r.kind == "comment_flag"}

        self.assertIn("collect", subcommands)
        self.assertIn("--state-dir", top_flags)
        self.assertTrue(
            {"--task-file", "--repo", "--allowed-file", "--verify", "--data-level", "--state-dir", "--title", "--run-id"}
            <= run_flags
        )
        self.assertTrue({"--data-level", "--run-id"} <= comment_flags)

        errors = validate_doc_cli_refs(refs, self.spec)
        self.assertEqual(errors, [], "\n".join(errors))

    def test_product_bot_contract_fenced_blocks_match_real_cli(self) -> None:
        text = (DOCS_DIR / "product-bot-contract.md").read_text(encoding="utf-8")
        refs = extract_doc_cli_refs("docs/product-bot-contract.md", text, self.spec)

        subcommands = {r.value for r in refs if r.kind == "subcommand"}
        expected_flow = {
            "intake-handover",
            "plan",
            "status",
            "next",
            "route",
            "dispatch",
            "report",
            "accept",
            "open-pr",
        }
        self.assertEqual(subcommands, expected_flow)

        errors = validate_doc_cli_refs(refs, self.spec)
        self.assertEqual(errors, [], "\n".join(errors))


class DocsCliNegativeTests(unittest.TestCase):
    """Negative tests confirming drifted docs or parsers fail loudly."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.spec = load_cli_spec()

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="workro-docs-cli-")
        self.tmp_root = Path(os.path.realpath(self._td.name))

    def tearDown(self) -> None:
        self._td.cleanup()

    def _write_doc(self, name: str, content: str) -> Path:
        path = self.tmp_root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def test_rejects_unknown_workro_subcommand_in_shell_fence(self) -> None:
        doc = self._write_doc(
            "quickstart.md",
            "# Bad doc\n```sh\nworkro --state-dir /tmp/s ghost-subcmd n1\n```\n",
        )
        refs = extract_doc_cli_refs("docs/quickstart.md", doc.read_text(encoding="utf-8"), self.spec)
        errors = validate_doc_cli_refs(refs, self.spec)
        self.assertEqual(errors, ["docs/quickstart.md:3: unknown workro subcommand 'ghost-subcmd'"])

    def test_rejects_unknown_workro_top_level_and_subcommand_flags(self) -> None:
        doc = self._write_doc(
            "quickstart.md",
            (
                "# Bad flags\n"
                "```sh\n"
                "workro --ghost-top=1 dispatch n1 --spec-file s.md --ghost-sub val\n"
                "workro collect n1 --title wrong-subcmd-flag\n"
                "python3 -I -B -m workro open-pr n1 --not-a-flag\n"
                "```\n"
            ),
        )
        refs = extract_doc_cli_refs("docs/quickstart.md", doc.read_text(encoding="utf-8"), self.spec)
        errors = validate_doc_cli_refs(refs, self.spec)
        self.assertEqual(
            errors,
            [
                "docs/quickstart.md:3: unknown workro top-level flag '--ghost-top'",
                "docs/quickstart.md:3: unknown flag '--ghost-sub' for 'workro dispatch'",
                "docs/quickstart.md:4: unknown flag '--title' for 'workro collect'",
                "docs/quickstart.md:5: unknown flag '--not-a-flag' for 'workro open-pr'",
            ],
        )

    def test_rejects_unknown_workro_run_flag_and_comment_flag(self) -> None:
        doc = self._write_doc(
            "quickstart.md",
            (
                "# Bad run flags\n"
                "```sh\n"
                "# pass --phantom-comment-flag when retrying\n"
                "WORKRO_CONFIG_DIR=/tmp/cfg \\\n"
                "  bin/workro-run \\\n"
                "  --repo owner/name \\\n"
                "  --verify \"python3 -I -B -m unittest --verbose\" \\\n"
                "  --no-rework \\\n"
                "  --bogus-run-flag=1\n"
                "python3 -I -B bin/workro-run --no-rework --bogus-after-bool\n"
                "```\n"
            ),
        )
        refs = extract_doc_cli_refs("docs/quickstart.md", doc.read_text(encoding="utf-8"), self.spec)
        errors = validate_doc_cli_refs(refs, self.spec)
        self.assertEqual(
            errors,
            [
                "docs/quickstart.md:3: unknown long flag '--phantom-comment-flag' in fenced comment",
                "docs/quickstart.md:9: unknown flag '--bogus-run-flag' for 'bin/workro-run'",
                "docs/quickstart.md:10: unknown flag '--bogus-after-bool' for 'bin/workro-run'",
            ],
        )

    def test_value_flag_does_not_swallow_following_long_flag(self) -> None:
        doc = self._write_doc(
            "quickstart.md",
            (
                "# Value flag followed by another long flag\n"
                "```sh\n"
                "workro --state-dir --ghost-top-after-val dispatch n1\n"
                "workro dispatch n1 --spec-file --ghost-sub-after-val\n"
                "bin/workro-run --title --not-a-real-flag\n"
                "```\n"
            ),
        )
        refs = extract_doc_cli_refs("docs/quickstart.md", doc.read_text(encoding="utf-8"), self.spec)
        errors = validate_doc_cli_refs(refs, self.spec)
        self.assertEqual(
            errors,
            [
                "docs/quickstart.md:3: unknown workro top-level flag '--ghost-top-after-val'",
                "docs/quickstart.md:4: unknown flag '--ghost-sub-after-val' for 'workro dispatch'",
                "docs/quickstart.md:5: unknown flag '--not-a-real-flag' for 'bin/workro-run'",
            ],
        )

    def test_rejects_unknown_subcommand_in_arrow_flow_fence(self) -> None:
        doc = self._write_doc(
            "product-bot-contract.md",
            (
                "## Flow\n"
                "```\n"
                "intake-handover → plan → (invented-step) → open-pr\n"
                "```\n"
            ),
        )
        refs = extract_doc_cli_refs("docs/product-bot-contract.md", doc.read_text(encoding="utf-8"), self.spec)
        errors = validate_doc_cli_refs(refs, self.spec)
        self.assertEqual(errors, ["docs/product-bot-contract.md:3: unknown workro subcommand 'invented-step'"])

    def test_rejects_unknown_flag_in_arrow_flow_fence(self) -> None:
        doc = self._write_doc(
            "product-bot-contract.md",
            (
                "## Flow\n"
                "```\n"
                "dispatch --not-a-real-flag → open-pr\n"
                "```\n"
            ),
        )
        refs = extract_doc_cli_refs("docs/product-bot-contract.md", doc.read_text(encoding="utf-8"), self.spec)
        errors = validate_doc_cli_refs(refs, self.spec)
        self.assertEqual(
            errors,
            ["docs/product-bot-contract.md:3: unknown flag '--not-a-real-flag' for 'workro dispatch'"],
        )

    def test_ignores_json_fences_and_excluded_operator_guide(self) -> None:
        docs_copy = self.tmp_root / "docs"
        self._write_doc(
            "docs/quickstart.md",
            (
                "```json\n"
                "{\"note\": \"workro --not-checked-in-json fake-sub\"}\n"
                "workro ghost-sub\n"
                "```\n"
                "```sh\n"
                "workro --state-dir /tmp/s collect n1\n"
                "```\n"
            ),
        )
        self._write_doc(
            "docs/product-bot-contract.md",
            "```\nintake-handover → open-pr\n```\n",
        )
        self._write_doc(
            "docs/operator-guide.md",
            "```sh\nworkro definitely-invalid-op-subcmd --invalid-op-flag\n```\n",
        )
        refs, errors = validate_checked_docs(docs_copy, self.spec)
        self.assertEqual(errors, [])
        self.assertTrue(any(r.doc == "docs/quickstart.md" and r.value == "collect" for r in refs))
        self.assertTrue(any(r.doc == "docs/product-bot-contract.md" and r.value == "open-pr" for r in refs))
        self.assertFalse(any("operator-guide.md" in r.doc for r in refs))

    def test_detects_real_doc_drift_if_parser_drops_documented_command_or_flag(self) -> None:
        reduced_subs = dict(self.spec.workro_subcommands)
        reduced_subs.pop("collect")
        reduced_run_flags = self.spec.workro_run_flags - frozenset({"--data-level"})
        drifted_spec = CliSpec(
            workro_top_flags=self.spec.workro_top_flags,
            workro_top_value_flags=self.spec.workro_top_value_flags,
            workro_subcommands=reduced_subs,
            workro_subcommand_value_flags=self.spec.workro_subcommand_value_flags,
            workro_run_flags=reduced_run_flags,
            workro_run_value_flags=self.spec.workro_run_value_flags,
        )
        _, errors = validate_checked_docs(DOCS_DIR, drifted_spec)
        self.assertTrue(any("docs/quickstart.md:" in err and "'collect'" in err for err in errors), errors)
        self.assertTrue(any("docs/quickstart.md:" in err and "'--data-level'" in err for err in errors), errors)


class DocsCliReadmeTests(unittest.TestCase):
    """Repo-root README fences and inline workro invocations match the live parser."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.spec = load_cli_spec()

    def _errors(self, text: str) -> List[str]:
        return validate_doc_cli_refs(extract_readme_cli_refs(text, self.spec), self.spec)

    def test_sh_fence_unknown_subcommand_names_readme(self) -> None:
        errors = self._errors("```sh\nworkro not-a-command\n```\n")
        self.assertEqual(errors, ["README.md:2: unknown workro subcommand 'not-a-command'"])

    def test_inline_unknown_subcommand_names_readme(self) -> None:
        errors = self._errors("Run `workro not-a-command`.\n")
        self.assertEqual(errors, ["README.md:1: unknown workro subcommand 'not-a-command'"])

    def test_inline_unknown_long_flag_names_readme(self) -> None:
        errors = self._errors("Run `workro collect <node> --not-a-flag`.\n")
        self.assertEqual(errors, ["README.md:1: unknown flag '--not-a-flag' for 'workro collect'"])

    def test_arrow_chain_and_probe_flags_are_not_workro_invocations(self) -> None:
        text = (
            "`intake-handover -> plan -> next -> route -> dispatch -> collect/report -> review -> accept -> open-pr`\n"
            "python3 scripts/probe_orca.py `--agent <name>` `--not-a-probe-flag`\n"
        )
        self.assertEqual(extract_readme_cli_refs(text, self.spec), [])

    def test_live_readme_status_and_collect_match_parser(self) -> None:
        text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        refs = extract_readme_cli_refs(text, self.spec)
        subcommands = {ref.value for ref in refs if ref.kind == "subcommand"}
        self.assertIn("status", subcommands)
        self.assertIn("collect", subcommands)
        self.assertEqual(self._errors(text), [])


class GoMdLocalPrSelectionTests(unittest.TestCase):
    """docs/go.md documents local PR test narrowing via existing CI selectors."""

    def test_go_md_local_pr_test_selection_section_and_scripts(self) -> None:
        text = (DOCS_DIR / "go.md").read_text(encoding="utf-8")
        self.assertIn("## Local PR test selection", text)
        self.assertIn("select_pr_tests.py", text)
        self.assertIn("changed_paths.py", text)


class AllDocsAndSkillsCliParityTests(unittest.TestCase):
    """Validate CLI subcommands and flags across every doc, README, and skill file."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.spec = load_cli_spec()

    def test_all_repo_docs_and_skills_match_live_cli(self) -> None:
        docs = iter_all_cli_docs(REPO_ROOT)
        rels = {p.relative_to(REPO_ROOT).as_posix() for p in docs}
        self.assertIn("README.md", rels)
        self.assertIn("docs/operator-guide.md", rels)
        self.assertIn("scripts/live-board/README.md", rels)
        self.assertIn("skills/workro-decompose/SKILL.md", rels)

        refs, errors = validate_all_docs_cli(REPO_ROOT, self.spec)
        self.assertEqual(errors, [], "\n".join(errors))

        checked_docs = {r.doc for r in refs}
        self.assertIn("docs/operator-guide.md", checked_docs)
        self.assertIn("skills/workro-decompose/SKILL.md", checked_docs)
        subcommands = {r.value for r in refs if r.kind == "subcommand"}
        self.assertTrue({"go", "doctor", "collect", "dispatch", "status"} <= subcommands)
        skill_flags = {r.value for r in refs if r.doc == "skills/workro-decompose/SKILL.md"}
        self.assertIn("--task-spec", skill_flags)

    def test_rejects_drifted_cli_in_operator_guide_and_skills_md(self) -> None:
        with tempfile.TemporaryDirectory(prefix="workro-all-docs-cli-") as raw_td:
            root = Path(os.path.realpath(raw_td))
            (root / "docs").mkdir(parents=True)
            (root / "skills" / "demo").mkdir(parents=True)
            (root / "scripts" / "live-board").mkdir(parents=True)

            (root / "README.md").write_text("Run `workro status`.\n", encoding="utf-8")
            (root / "docs" / "operator-guide.md").write_text(
                "Run `workro --state-dir /tmp/s doctor --not-a-doctor-flag`.\n",
                encoding="utf-8",
            )
            (root / "skills" / "demo" / "SKILL.md").write_text(
                "Pass `bin/workro-run --invented-skill-flag`.\n",
                encoding="utf-8",
            )
            (root / "scripts" / "live-board" / "README.md").write_text(
                "```sh\nworkro ghost-board-cmd\n```\n",
                encoding="utf-8",
            )

            _, errors = validate_all_docs_cli(root, self.spec)
            self.assertEqual(
                errors,
                [
                    "docs/operator-guide.md:1: unknown flag '--not-a-doctor-flag' for 'workro doctor'",
                    "scripts/live-board/README.md:2: unknown workro subcommand 'ghost-board-cmd'",
                    "skills/demo/SKILL.md:1: unknown flag '--invented-skill-flag' for 'bin/workro-run'",
                ],
            )


if __name__ == "__main__":
    unittest.main()
