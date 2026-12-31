"""Pure-Python 3.9+ TOML subset parser for verify_suggest (stdlib only)."""
from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any, Dict, List, Optional

_TOML_BARE_KEY_RE = re.compile(r"[A-Za-z0-9_-]+")
_TOML_ESCAPES = {
    '"': '"',
    "\\": "\\",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
}


def _ensure_toml_table(root: Dict[str, Any], keys: Sequence[str]) -> Dict[str, Any]:
    cur: Dict[str, Any] = root
    for key in keys:
        nxt = cur.get(key)
        if nxt is None:
            nxt = {}
            cur[key] = nxt
        elif isinstance(nxt, list) and nxt and isinstance(nxt[-1], dict):
            nxt = nxt[-1]
        elif not isinstance(nxt, dict):
            raise ValueError("cannot traverse non-table TOML entry")
        cur = nxt
    return cur


def _set_toml_path(target: Dict[str, Any], keys: Sequence[str], value: Any) -> None:
    parent = _ensure_toml_table(target, keys[:-1])
    parent[keys[-1]] = value


def _parse_toml_subset(text: str) -> Optional[Dict[str, Any]]:
    """Parse a TOML document into nested dicts/lists/strings using only Python 3.9 stdlib."""
    if text.startswith("\ufeff"):
        text = text[1:]
    n = len(text)
    pos = 0

    def skip_ws_inline() -> None:
        nonlocal pos
        while pos < n and text[pos] in (" ", "\t"):
            pos += 1

    def skip_ws_and_comments() -> None:
        nonlocal pos
        while pos < n:
            ch = text[pos]
            if ch in (" ", "\t", "\r", "\n"):
                pos += 1
            elif ch == "#":
                while pos < n and text[pos] != "\n":
                    pos += 1
            else:
                break

    def parse_basic_string(multiline: bool) -> str:
        nonlocal pos
        pos += 3 if multiline else 1
        if multiline:
            if text.startswith("\r\n", pos):
                pos += 2
            elif pos < n and text[pos] == "\n":
                pos += 1
        out: List[str] = []
        while pos < n:
            if multiline and text.startswith('"""', pos):
                q_end = pos
                while q_end < n and text[q_end] == '"':
                    q_end += 1
                count = q_end - pos
                if count > 5:
                    raise ValueError("invalid multiline basic string delimiter")
                out.append('"' * (count - 3))
                pos = q_end
                return "".join(out)
            ch = text[pos]
            if not multiline and ch == '"':
                pos += 1
                return "".join(out)
            if not multiline and ch in ("\n", "\r"):
                raise ValueError("unterminated basic string")
            if ch == "\\":
                pos += 1
                if pos >= n:
                    raise ValueError("unterminated escape sequence")
                esc = text[pos]
                if multiline and esc in (" ", "\t", "\r", "\n"):
                    while pos < n and text[pos] in (" ", "\t"):
                        pos += 1
                    if pos >= n or text[pos] not in ("\r", "\n"):
                        raise ValueError("invalid line-ending backslash")
                    while pos < n and text[pos] in (" ", "\t", "\r", "\n"):
                        pos += 1
                elif esc in _TOML_ESCAPES:
                    out.append(_TOML_ESCAPES[esc])
                    pos += 1
                elif esc in ("u", "U"):
                    width = 4 if esc == "u" else 8
                    hex_part = text[pos + 1:pos + 1 + width]
                    if len(hex_part) != width:
                        raise ValueError("short unicode escape")
                    out.append(chr(int(hex_part, 16)))
                    pos += 1 + width
                else:
                    raise ValueError(f"invalid TOML escape: \\{esc}")
            else:
                out.append(ch)
                pos += 1
        raise ValueError("unterminated basic string")

    def parse_literal_string(multiline: bool) -> str:
        nonlocal pos
        pos += 3 if multiline else 1
        if multiline:
            if text.startswith("\r\n", pos):
                pos += 2
            elif pos < n and text[pos] == "\n":
                pos += 1
        out: List[str] = []
        while pos < n:
            if multiline and text.startswith("'''", pos):
                q_end = pos
                while q_end < n and text[q_end] == "'":
                    q_end += 1
                count = q_end - pos
                if count > 5:
                    raise ValueError("invalid multiline literal string delimiter")
                out.append("'" * (count - 3))
                pos = q_end
                return "".join(out)
            ch = text[pos]
            if not multiline and ch == "'":
                pos += 1
                return "".join(out)
            if not multiline and ch in ("\n", "\r"):
                raise ValueError("unterminated literal string")
            out.append(ch)
            pos += 1
        raise ValueError("unterminated literal string")

    def parse_key_segment() -> str:
        nonlocal pos
        skip_ws_inline()
        if pos >= n:
            raise ValueError("expected TOML key")
        if text[pos] == '"':
            return parse_basic_string(False)
        if text[pos] == "'":
            return parse_literal_string(False)
        hit = _TOML_BARE_KEY_RE.match(text, pos)
        if hit is None:
            raise ValueError("invalid TOML key")
        pos = hit.end()
        return hit.group(0)

    def parse_dotted_key() -> List[str]:
        nonlocal pos
        parts = [parse_key_segment()]
        while True:
            skip_ws_inline()
            if pos < n and text[pos] == ".":
                pos += 1
                parts.append(parse_key_segment())
            else:
                break
        return parts

    def parse_value(depth: int) -> Any:
        nonlocal pos
        if depth > 32:
            raise ValueError("TOML nesting too deep")
        if pos >= n:
            raise ValueError("expected TOML value")
        if text.startswith('"""', pos):
            return parse_basic_string(True)
        if text.startswith("'''", pos):
            return parse_literal_string(True)
        ch = text[pos]
        if ch == '"':
            return parse_basic_string(False)
        if ch == "'":
            return parse_literal_string(False)
        if ch == "[":
            pos += 1
            items: List[Any] = []
            while True:
                skip_ws_and_comments()
                if pos >= n:
                    raise ValueError("unterminated TOML array")
                if text[pos] == "]":
                    pos += 1
                    return items
                items.append(parse_value(depth + 1))
                skip_ws_and_comments()
                if pos < n and text[pos] == ",":
                    pos += 1
                    continue
                if pos < n and text[pos] == "]":
                    pos += 1
                    return items
                raise ValueError("expected ',' or ']' in TOML array")
        if ch == "{":
            pos += 1
            tbl: Dict[str, Any] = {}
            while True:
                skip_ws_and_comments()
                if pos >= n:
                    raise ValueError("unterminated TOML inline table")
                if text[pos] == "}":
                    pos += 1
                    return tbl
                keys = parse_dotted_key()
                skip_ws_inline()
                if pos >= n or text[pos] != "=":
                    raise ValueError("expected '=' in TOML inline table")
                pos += 1
                skip_ws_inline()
                val = parse_value(depth + 1)
                _set_toml_path(tbl, keys, val)
                skip_ws_and_comments()
                if pos < n and text[pos] == ",":
                    pos += 1
                    continue
                if pos < n and text[pos] == "}":
                    pos += 1
                    return tbl
                raise ValueError("expected ',' or '}' in TOML inline table")
        start = pos
        while pos < n and text[pos] not in ",]}#\r\n":
            pos += 1
        token = text[start:pos].strip()
        if not token:
            raise ValueError("empty TOML value")
        return token

    root: Dict[str, Any] = {}
    current: Dict[str, Any] = root
    try:
        while True:
            skip_ws_and_comments()
            if pos >= n:
                break
            if text.startswith("[[", pos):
                pos += 2
                keys = parse_dotted_key()
                skip_ws_inline()
                if not text.startswith("]]", pos):
                    raise ValueError("expected ']]' closing array table header")
                pos += 2
                parent = _ensure_toml_table(root, keys[:-1])
                arr = parent.get(keys[-1])
                if arr is None:
                    arr = []
                    parent[keys[-1]] = arr
                elif not isinstance(arr, list):
                    raise ValueError("cannot redefine non-array as array table")
                entry: Dict[str, Any] = {}
                arr.append(entry)
                current = entry
            elif text[pos] == "[":
                pos += 1
                keys = parse_dotted_key()
                skip_ws_inline()
                if pos >= n or text[pos] != "]":
                    raise ValueError("expected ']' closing table header")
                pos += 1
                current = _ensure_toml_table(root, keys)
            else:
                keys = parse_dotted_key()
                skip_ws_inline()
                if pos >= n or text[pos] != "=":
                    raise ValueError("expected '=' in TOML assignment")
                pos += 1
                skip_ws_inline()
                val = parse_value(0)
                _set_toml_path(current, keys, val)
            skip_ws_inline()
            if pos < n and text[pos] == "#":
                while pos < n and text[pos] != "\n":
                    pos += 1
            if pos < n and text[pos] not in ("\r", "\n"):
                raise ValueError("unexpected trailing content in TOML line")
    except ValueError:
        return None
    return root

__all__ = [
    "_TOML_BARE_KEY_RE",
    "_TOML_ESCAPES",
    "_ensure_toml_table",
    "_set_toml_path",
    "_parse_toml_subset",
]
