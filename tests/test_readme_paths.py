"""Guard README.md against stale repository-relative paths."""

from __future__ import annotations

import os
from pathlib import Path
import re
import tempfile
import unittest
from typing import AbstractSet, Iterable, List, Optional, Sequence, Set, Tuple


REPO_ROOT = Path(os.path.realpath(__file__)).parent.parent

CANONICAL_TOP_DIRS = frozenset(
    {
        "src",
        "docs",
        "tests",
        "bin",
        "scripts",
        "config",
        "catalog",
        "vendor",
        "examples",
        "skills",
        ".github",
    }
)

CANONICAL_ROOT_FILES = frozenset(
    {
        "pyproject.toml",
        "LICENSE",
        "README.md",
        ".gitignore",
        ".leakscan-allow",
    }
)

_URL_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
_LINE_SUFFIX_RE = re.compile(r":\d+(?:-\d+)?$")
_FENCE_OPEN_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})(.*)$")
_MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([ \t]*<[^<>\r\n]*>(?:[ \t]+[^)\r\n]*)?|[^)\r\n]+)\)")
_MD_REF_DEF_RE = re.compile(r"^[ ]{0,3}\[[^\]]+\]:[ \t]*(.+)$", re.MULTILINE)
_ENV_ASSIGN_RE = re.compile(r"^[A-Z_][A-Z0-9_]*=(.+)$")


def _repo_top_entries(_repo_root: Path = REPO_ROOT) -> Tuple[Set[str], Set[str]]:
    """Return the fixed set of tracked top-level directories and root files."""
    return set(CANONICAL_TOP_DIRS), set(CANONICAL_ROOT_FILES)


def _split_fenced_blocks(markdown_text: str) -> Tuple[str, List[str]]:
    """Split markdown into non-fenced prose and a list of fenced code block bodies."""
    prose_lines: List[str] = []
    fenced_blocks: List[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    current_block: List[str] = []

    for line in markdown_text.splitlines():
        if not in_fence:
            match = _FENCE_OPEN_RE.match(line)
            if match:
                marker = match.group(1)
                info = match.group(2)
                # CommonMark: backtick fence info strings cannot contain backticks.
                if marker[0] == "`" and "`" in info:
                    prose_lines.append(line)
                    continue
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
                current_block = []
                continue
            prose_lines.append(line)
        else:
            stripped = line.lstrip(" ")
            indent = len(line) - len(stripped)
            if (
                indent <= 3
                and stripped
                and set(stripped.rstrip(" \t")) == {fence_char}
                and len(stripped.rstrip(" \t")) >= fence_len
            ):
                fenced_blocks.append("\n".join(current_block))
                in_fence = False
                fence_char = ""
                fence_len = 0
                current_block = []
                continue
            current_block.append(line)

    if in_fence and current_block:
        fenced_blocks.append("\n".join(current_block))

    return "\n".join(prose_lines), fenced_blocks


def _extract_inline_code_spans(prose_text: str) -> Tuple[List[str], str]:
    """Extract CommonMark backtick inline code spans and return remaining prose."""
    spans: List[str] = []
    outside_parts: List[str] = []
    n = len(prose_text)
    i = 0

    while i < n:
        if prose_text[i] != "`":
            outside_parts.append(prose_text[i])
            i += 1
            continue

        run_end = i
        while run_end < n and prose_text[run_end] == "`":
            run_end += 1
        tick_len = run_end - i

        search = run_end
        closing_start = -1
        while search < n:
            if prose_text[search] == "`":
                close_end = search
                while close_end < n and prose_text[close_end] == "`":
                    close_end += 1
                if close_end - search == tick_len:
                    closing_start = search
                    break
                search = close_end
            else:
                search += 1

        if closing_start == -1:
            outside_parts.append(prose_text[i:run_end])
            i = run_end
            continue

        content = prose_text[run_end:closing_start]
        spans.append(content)
        outside_parts.append(" ")
        i = closing_start + tick_len

    return spans, "".join(outside_parts)


def _parse_link_destination(raw: str) -> Optional[str]:
    """Parse a CommonMark inline or reference link destination, unwrapping <...>."""
    text = raw.strip()
    if not text:
        return None
    if text.startswith("<"):
        close = text.find(">")
        if close == -1:
            return text
        after = text[close + 1 :].strip()
        if not after or (
            text[close + 1 : close + 2].isspace()
            and after[0] in ("'", '"', "(")
        ):
            return text[1:close].strip() or None
        return text.split(None, 1)[0]
    return text.split(None, 1)[0]


def _extract_link_targets(plain_prose: str) -> List[str]:
    """Extract raw markdown link destinations (inline and reference definitions)."""
    targets: List[str] = []
    for match in _MD_LINK_RE.finditer(plain_prose):
        dest = _parse_link_destination(match.group(1))
        if dest:
            targets.append(dest)
    for match in _MD_REF_DEF_RE.finditer(plain_prose):
        dest = _parse_link_destination(match.group(1))
        if dest:
            targets.append(dest)
    return targets


def _strip_fenced_markdown_links(block: str) -> str:
    """Remove markdown links and reference definitions inside fenced code blocks."""
    cleaned = _MD_LINK_RE.sub(" ", block)
    return _MD_REF_DEF_RE.sub(" ", cleaned)


def _tokenize_code(code_text: str) -> Iterable[str]:
    """Split an inline code span or fenced block into whitespace-delimited tokens."""
    for token in code_text.split():
        yield token


def _normalize_candidate(
    raw: str,
    top_dirs: AbstractSet[str],
    root_files: AbstractSet[str],
    *,
    is_link: bool = False,
) -> Optional[str]:
    """Return a normalized repo-relative path if raw refers to one, else None."""
    token = raw.strip()
    if not token:
        return None

    # Handle --flag=value or ENV_VAR=value inside shell commands.
    if not is_link:
        if token.startswith("-") and "=" in token:
            token = token.split("=", 1)[1]
        else:
            env_match = _ENV_ASSIGN_RE.match(token)
            if env_match:
                token = env_match.group(1)

    # Trim outer quotes and punctuation without touching angle brackets or glob chars.
    token = token.strip("\"'(),;。，、")
    if not token:
        return None

    # Skip URLs, anchors, absolute paths, and tilde paths before stripping suffixes.
    if (
        "://" in token
        or token.startswith("//")
        or token.startswith("git@")
        or token.startswith("#")
        or token.startswith("/")
        or token.startswith("\\")
        or token.startswith("~")
    ):
        return None

    # Strip fragment first (fragments follow any query string).
    if "#" in token:
        token = token.split("#", 1)[0]

    # Strip link query strings (?...) before checking '?' globs, while preserving
    # wildcard filenames like docs/guide-?.md.
    if is_link and "?" in token:
        path_part, query_part = token.split("?", 1)
        if not query_part.startswith("."):
            token = path_part

    # Strip trailing :line / :start-end locator before scheme check.
    token = _LINE_SUFFIX_RE.sub("", token)
    token = token.rstrip(":")
    if not token:
        return None

    # Skip URL schemes, placeholders, and globs.
    if (
        _URL_SCHEME_RE.match(token)
        or "<" in token
        or ">" in token
        or "{" in token
        or "}" in token
        or "$" in token
        or "*" in token
        or "?" in token
        or "[" in token
        or "]" in token
        or "..." in token
    ):
        return None

    while token.startswith("./"):
        token = token[2:]

    if not token or token.startswith("/") or token.startswith("~") or token.startswith(".."):
        return None

    if "/" in token:
        head = token.split("/", 1)[0]
        if head in top_dirs:
            return token
        return None

    if token in root_files:
        return token

    return None


def collect_readme_paths(markdown_text: str, repo_root: Path = REPO_ROOT) -> List[str]:
    """Collect sorted unique repo-relative paths quoted in markdown_text."""
    top_dirs, root_files = _repo_top_entries(repo_root)
    prose, fenced_blocks = _split_fenced_blocks(markdown_text)
    inline_spans, plain_prose = _extract_inline_code_spans(prose)
    link_targets = _extract_link_targets(plain_prose)

    collected: Set[str] = set()

    for target in link_targets:
        normalized = _normalize_candidate(target, top_dirs, root_files, is_link=True)
        if normalized is not None:
            collected.add(normalized)

    for span in inline_spans:
        for token in _tokenize_code(span):
            normalized = _normalize_candidate(token, top_dirs, root_files)
            if normalized is not None:
                collected.add(normalized)

    for block in fenced_blocks:
        for token in _tokenize_code(_strip_fenced_markdown_links(block)):
            normalized = _normalize_candidate(token, top_dirs, root_files)
            if normalized is not None:
                collected.add(normalized)

    return sorted(collected)


def find_missing_readme_paths(markdown_text: str, repo_root: Path = REPO_ROOT) -> List[str]:
    """Return sorted repo-relative paths quoted in markdown_text that do not exist."""
    real_root = Path(os.path.realpath(repo_root))
    missing: List[str] = []

    for rel in collect_readme_paths(markdown_text, real_root):
        target = real_root / rel
        if not target.exists():
            missing.append(rel)
            continue
        if rel.endswith("/") and not target.is_dir():
            missing.append(rel)
            continue
        real_target = Path(os.path.realpath(target))
        if os.path.commonpath([str(real_root), str(real_target)]) != str(real_root):
            missing.append(rel)

    return missing


def _create_temp_repo_files(root: Path, files: Sequence[str]) -> None:
    """Create empty files under root for synthetic test fixtures."""
    for rel in files:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("placeholder\n", encoding="utf-8")


class TestReadmePaths(unittest.TestCase):
    """Verify every repo-relative path quoted in README.md exists and test the collector."""

    def test_readme_quoted_paths_exist(self) -> None:
        readme_path = REPO_ROOT / "README.md"
        self.assertTrue(readme_path.is_file(), f"missing {readme_path}")
        readme_text = readme_path.read_text(encoding="utf-8")

        collected = collect_readme_paths(readme_text, REPO_ROOT)
        expected_present = {
            ".leakscan-allow",
            "LICENSE",
            "README.md",
            "bin/workro-run",
            "docs/operator-guide.md",
            "docs/product-bot-contract.md",
            "docs/quickstart.md",
            "examples/product-bot-handover.example.json",
            "scripts/leak_scan.py",
            "scripts/probe_orca.py",
        }
        self.assertTrue(
            expected_present.issubset(set(collected)),
            f"collector missed expected README paths: {sorted(expected_present - set(collected))}",
        )

        missing = find_missing_readme_paths(readme_text, REPO_ROOT)
        self.assertEqual(
            [],
            missing,
            f"README.md references missing repo-relative paths: {missing}",
        )

    def test_negative_missing_path_in_inline_sample(self) -> None:
        with tempfile.TemporaryDirectory() as raw_td:
            root = Path(os.path.realpath(raw_td))
            _create_temp_repo_files(root, ("docs/present.md", "LICENSE"))

            sample = "\n".join(
                [
                    "# Sample README",
                    "",
                    "See `docs/present.md` and `docs/missing.md`.",
                    "Also read [Old Script](scripts/deleted_tool.py) and [License](LICENSE).",
                    "Metadata lives in `pyproject.toml`.",
                    "Run `python3 scripts/missing_cmd.py --flag`.",
                    "",
                    "```sh",
                    "python3 bin/no-such-tool",
                    "```",
                ]
            )

            collected = collect_readme_paths(sample, root)
            self.assertEqual(
                [
                    "LICENSE",
                    "bin/no-such-tool",
                    "docs/missing.md",
                    "docs/present.md",
                    "pyproject.toml",
                    "scripts/deleted_tool.py",
                    "scripts/missing_cmd.py",
                ],
                collected,
            )

            missing = find_missing_readme_paths(sample, root)
            self.assertEqual(
                [
                    "bin/no-such-tool",
                    "docs/missing.md",
                    "pyproject.toml",
                    "scripts/deleted_tool.py",
                    "scripts/missing_cmd.py",
                ],
                missing,
            )

    def test_collector_skips_urls_absolute_tilde_globs_and_placeholders(self) -> None:
        with tempfile.TemporaryDirectory() as raw_td:
            root = Path(os.path.realpath(raw_td))
            _create_temp_repo_files(root, ("docs/present.md",))

            sample = "\n".join(
                [
                    "# Skip Rules",
                    "- URLs: [site](https://example.com/docs/missing.md), `http://example.com/scripts/a.py`, `ssh://example.invalid/src/a.py`, [anchor](#section)",
                    "- Absolute: `/path/to/docs/missing.md`, [abs](/etc/hosts)",
                    "- Tilde: `~/docs/missing.md`, `~other/scripts/a.py`, [tilde](~/bin/tool)",
                    "- Globs: `tests/test_*.py`, `docs/guide-?.md`, `src/[a-z].py`, [glob](docs/*.md)",
                    "- Placeholders: `docs/<name>.md`, `<repo>/scripts/run.py`, `workro dispatch --spec <spec.txt>`, [ph](docs/<slug>.md)",
                    "- Non-repo tokens: `owner/name`, `collect/report`, `local-exec.json`, `path:regex`",
                ]
            )

            self.assertEqual([], collect_readme_paths(sample, root))
            self.assertEqual([], find_missing_readme_paths(sample, root))

    def test_markdown_link_fragments_and_symlinked_temp_root(self) -> None:
        with tempfile.TemporaryDirectory() as raw_td:
            base = Path(os.path.realpath(raw_td))
            real_repo = base / "real_repo"
            real_repo.mkdir()
            _create_temp_repo_files(real_repo, ("docs/present.md", "config/routing.json"))

            link_repo = base / "link_repo"
            os.symlink(str(real_repo), str(link_repo))

            sample = "\n".join(
                [
                    "See [Guide](docs/present.md#install), [Rel](./docs/present.md),",
                    '[Titled](docs/present.md "Guide Title"), and [Broken](docs/absent.md#top).',
                    "Pass `--config=config/routing.json`.",
                ]
            )

            self.assertEqual(
                ["config/routing.json", "docs/absent.md", "docs/present.md"],
                collect_readme_paths(sample, link_repo),
            )
            self.assertEqual(
                ["docs/absent.md"],
                find_missing_readme_paths(sample, link_repo),
            )

    def test_multi_backtick_and_fenced_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as raw_td:
            root = Path(os.path.realpath(raw_td))
            _create_temp_repo_files(root, ("docs/ok.md",))

            sample = "\n".join(
                [
                    "Use ``docs/missing_double.md`` or `docs/ok.md`.",
                    "",
                    "~~~sh",
                    "python3 scripts/missing_tilde_fence.py",
                    "~~~",
                    "",
                    "[RefLink]: docs/missing_ref.md",
                ]
            )

            self.assertEqual(
                ["docs/missing_double.md", "docs/missing_ref.md", "scripts/missing_tilde_fence.py"],
                find_missing_readme_paths(sample, root),
            )

    def test_angle_bracket_link_targets_checked(self) -> None:
        with tempfile.TemporaryDirectory() as raw_td:
            root = Path(os.path.realpath(raw_td))
            _create_temp_repo_files(root, ("docs/present.md",))

            sample = "\n".join(
                [
                    "See [Present](<docs/present.md>) and [Missing](<docs/missing-guide.md>).",
                    'Also [Titled](<docs/missing-titled.md> "Guide Title").',
                    "Skip placeholders [Ph](<docs/<slug>.md>), [RepoPh](<repo>/scripts/run.py), and `<docs/code-placeholder.md>`.",
                    "",
                    "[RefAngle]: <docs/missing-ref-angle.md>",
                ]
            )

            self.assertEqual(
                [
                    "docs/missing-guide.md",
                    "docs/missing-ref-angle.md",
                    "docs/missing-titled.md",
                    "docs/present.md",
                ],
                collect_readme_paths(sample, root),
            )
            self.assertEqual(
                [
                    "docs/missing-guide.md",
                    "docs/missing-ref-angle.md",
                    "docs/missing-titled.md",
                ],
                find_missing_readme_paths(sample, root),
            )

    def test_query_string_and_fragment_link_targets_checked(self) -> None:
        with tempfile.TemporaryDirectory() as raw_td:
            root = Path(os.path.realpath(raw_td))
            _create_temp_repo_files(root, ("docs/present.md",))

            sample = "\n".join(
                [
                    "See [OkQuery](docs/present.md?plain=1#top),",
                    "[MissingQuery](docs/missing-query.md?plain=1),",
                    "[MissingQueryFrag](docs/missing-qf.md?raw=1#L10),",
                    "[MissingFrag](docs/missing-frag.md#install),",
                    "[AngleQuery](<docs/missing-angle-q.md?plain=1#top>).",
                    "Skip globs `docs/guide-?.md`, [GlobLink](docs/guide-?.md), [Anchor](#sec), and [QueryOnly](?plain=1).",
                    "",
                    "[RefQuery]: docs/missing-ref-q.md?raw=true",
                ]
            )

            self.assertEqual(
                [
                    "docs/missing-angle-q.md",
                    "docs/missing-frag.md",
                    "docs/missing-qf.md",
                    "docs/missing-query.md",
                    "docs/missing-ref-q.md",
                    "docs/present.md",
                ],
                collect_readme_paths(sample, root),
            )
            self.assertEqual(
                [
                    "docs/missing-angle-q.md",
                    "docs/missing-frag.md",
                    "docs/missing-qf.md",
                    "docs/missing-query.md",
                    "docs/missing-ref-q.md",
                ],
                find_missing_readme_paths(sample, root),
            )

    def test_markdown_links_inside_fenced_code_blocks_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as raw_td:
            root = Path(os.path.realpath(raw_td))
            _create_temp_repo_files(root, ("docs/present.md",))

            sample = "\n".join(
                [
                    "Prose [Missing](docs/prose-missing.md) and [Present](docs/present.md).",
                    "",
                    "```markdown",
                    "[Fenced](docs/fenced-missing.md)",
                    "[FencedAngle](<docs/fenced-angle.md>)",
                    "[FencedQuery](docs/fenced-query.md?plain=1#top)",
                    "[FencedSpaced]( docs/fenced-spaced.md )",
                    "![FencedImg](docs/fenced-img.png)",
                    "[FencedRef]: docs/fenced-ref.md",
                    "```",
                    "",
                    "~~~md",
                    "[TildeFenced](docs/tilde-fenced-missing.md)",
                    "[TildeRef]: <docs/tilde-fenced-ref.md>",
                    "~~~",
                    "",
                    "```sh",
                    "python3 scripts/fenced-cmd-missing.py",
                    "```",
                ]
            )

            self.assertEqual(
                ["docs/present.md", "docs/prose-missing.md", "scripts/fenced-cmd-missing.py"],
                collect_readme_paths(sample, root),
            )
            self.assertEqual(
                ["docs/prose-missing.md", "scripts/fenced-cmd-missing.py"],
                find_missing_readme_paths(sample, root),
            )

    def test_untracked_top_level_dir_does_not_cause_false_failure(self) -> None:
        with tempfile.TemporaryDirectory() as raw_td:
            root = Path(os.path.realpath(raw_td))
            _create_temp_repo_files(root, ("docs/present.md",))
            (root / "owner").mkdir()
            (root / "collect").mkdir()

            sample = "\n".join(
                [
                    "Run `bin/workro-run --repo owner/name` after `collect/report`.",
                    "Also [OwnerLink](owner/name), `docs/present.md`, and [Missing](docs/missing.md).",
                ]
            )

            self.assertEqual(
                ["bin/workro-run", "docs/missing.md", "docs/present.md"],
                collect_readme_paths(sample, root),
            )
            self.assertEqual(
                ["bin/workro-run", "docs/missing.md"],
                find_missing_readme_paths(sample, root),
            )


def iter_repo_doc_files(repo_root: Path = REPO_ROOT) -> List[Path]:
    """Return sorted Markdown files across README.md, live-board README, docs/**, and skills/**."""
    real_root = Path(os.path.realpath(repo_root))
    found: List[Path] = []
    for single in ("README.md", "scripts/live-board/README.md"):
        candidate = real_root / single
        if candidate.is_file():
            found.append(candidate)
    for subdir in ("docs", "skills"):
        base = real_root / subdir
        if base.is_dir():
            found.extend(p for p in base.rglob("*.md") if p.is_file())
    return sorted(found, key=lambda p: p.relative_to(real_root).as_posix())


def _normalize_relative_link_target(raw: str) -> Optional[str]:
    """Normalize a non-URL markdown link target for resolution relative to the source doc."""
    token = raw.strip().strip("\"'")
    if not token:
        return None
    if (
        "://" in token
        or token.startswith("//")
        or token.startswith("git@")
        or token.startswith("#")
        or token.startswith("?")
        or token.startswith("/")
        or token.startswith("\\")
        or token.startswith("~")
    ):
        return None
    if "#" in token:
        token = token.split("#", 1)[0]
    if "?" in token:
        path_part, query_part = token.split("?", 1)
        if not query_part.startswith("."):
            token = path_part
    token = _LINE_SUFFIX_RE.sub("", token).rstrip(":")
    if not token:
        return None
    if (
        _URL_SCHEME_RE.match(token)
        or "<" in token
        or ">" in token
        or "{" in token
        or "}" in token
        or "$" in token
        or "*" in token
        or "?" in token
        or "[" in token
        or "]" in token
        or "..." in token
    ):
        return None
    return token


def find_broken_internal_links(doc_path: Path, repo_root: Path = REPO_ROOT) -> List[str]:
    """Return sorted human-readable errors for any broken or escaping internal Markdown link."""
    real_root = Path(os.path.realpath(repo_root))
    real_doc = Path(os.path.realpath(doc_path))
    rel_doc = real_doc.relative_to(real_root).as_posix()
    text = real_doc.read_text(encoding="utf-8")
    prose, _fenced = _split_fenced_blocks(text)
    _inline, plain_prose = _extract_inline_code_spans(prose)
    broken: List[str] = []

    for raw_target in _extract_link_targets(plain_prose):
        rel_target = _normalize_relative_link_target(raw_target)
        if rel_target is None:
            continue
        candidate = real_doc.parent / rel_target
        resolved = Path(os.path.realpath(candidate))
        try:
            in_repo = os.path.commonpath([str(real_root), str(resolved)]) == str(real_root)
        except ValueError:
            in_repo = False
        if not in_repo:
            broken.append(f"{rel_doc}: link escapes repository root: {raw_target!r}")
            continue
        if not candidate.exists():
            broken.append(f"{rel_doc}: broken link {raw_target!r}")
            continue
        if rel_target.endswith("/") and not candidate.is_dir():
            broken.append(f"{rel_doc}: directory link points to non-directory {raw_target!r}")

    return sorted(set(broken))


def find_unindexed_top_level_docs(repo_root: Path = REPO_ROOT) -> List[str]:
    """Return sorted top-level docs/*.md paths not referenced from README.md."""
    real_root = Path(os.path.realpath(repo_root))
    readme_text = (real_root / "README.md").read_text(encoding="utf-8")
    referenced = set(collect_readme_paths(readme_text, real_root))
    docs_dir = real_root / "docs"
    if not docs_dir.is_dir():
        return []
    top_docs = sorted(
        f"docs/{p.name}"
        for p in docs_dir.iterdir()
        if p.is_file() and p.suffix == ".md"
    )
    return [rel for rel in top_docs if rel not in referenced]


class TestAllDocsInternalLinksAndIndex(unittest.TestCase):
    """Validate internal Markdown links across all docs + skills and enforce zero orphaned docs."""

    def test_all_docs_and_skills_internal_links_resolve(self) -> None:
        docs = iter_repo_doc_files(REPO_ROOT)
        rels = {p.relative_to(REPO_ROOT).as_posix() for p in docs}
        self.assertIn("README.md", rels)
        self.assertIn("docs/operator-guide.md", rels)
        self.assertIn("docs/specs/keyless-vm-entry.md", rels)
        self.assertIn("scripts/live-board/README.md", rels)
        self.assertIn("skills/workro-decompose/SKILL.md", rels)

        broken: List[str] = []
        for doc_path in docs:
            broken.extend(find_broken_internal_links(doc_path, REPO_ROOT))
        self.assertEqual([], broken, "\n".join(broken))

        live_board_readme = (REPO_ROOT / "scripts" / "live-board" / "README.md").read_text(encoding="utf-8")
        self.assertEqual([], find_missing_readme_paths(live_board_readme, REPO_ROOT))

    def test_all_active_docs_are_indexed_from_readme(self) -> None:
        orphans = find_unindexed_top_level_docs(REPO_ROOT)
        self.assertEqual([], orphans, f"Unindexed top-level docs in README.md: {orphans}")
        for removed in (
            "docs/specs/highrisk-gate.md",
            "docs/specs/lineage-table.md",
            "docs/probes/local-2026-12-09.md",
            "docs/quota-relay-faq.md",
            "docs/stuck-stop.md",
        ):
            self.assertFalse((REPO_ROOT / removed).exists(), f"obsolete doc should stay removed: {removed}")

    def test_negative_broken_relative_link_and_escape_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as raw_td:
            root = Path(os.path.realpath(raw_td))
            _create_temp_repo_files(root, ("README.md", "docs/ok.md", "skills/demo/SKILL.md"))
            (root / "docs" / "guide.md").write_text(
                "Good [ok](ok.md#top), bad [miss](missing.md), escape [out](../../outside.txt).\n",
                encoding="utf-8",
            )
            (root / "skills" / "demo" / "SKILL.md").write_text(
                "See [Broken](../../docs/nope.md) and [External](https://example.com/x).\n",
                encoding="utf-8",
            )

            self.assertEqual(
                [
                    "docs/guide.md: broken link 'missing.md'",
                    "docs/guide.md: link escapes repository root: '../../outside.txt'",
                ],
                find_broken_internal_links(root / "docs" / "guide.md", root),
            )
            self.assertEqual(
                ["skills/demo/SKILL.md: broken link '../../docs/nope.md'"],
                find_broken_internal_links(root / "skills" / "demo" / "SKILL.md", root),
            )

    def test_negative_orphan_top_level_doc_detected(self) -> None:
        with tempfile.TemporaryDirectory() as raw_td:
            root = Path(os.path.realpath(raw_td))
            _create_temp_repo_files(root, ("docs/indexed.md", "docs/orphan.md"))
            (root / "README.md").write_text("See [Indexed](docs/indexed.md).\n", encoding="utf-8")
            self.assertEqual(["docs/orphan.md"], find_unindexed_top_level_docs(root))


if __name__ == "__main__":
    unittest.main()
