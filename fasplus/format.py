"""A deterministic, syntax-preserving formatter for FAS+ source files.

`fas fmt` runs as a source-to-source transformation that never changes the
token sequence of a file: it re-indents each line according to brace depth,
collapses redundant whitespace *between* tokens, removes trailing whitespace and
normalises blank lines. Because no token is ever inserted, removed, reordered or
split, a formatted file always parses to the same program — the invariant is
checked in `tests/test_format.py`.

Style rules (see ``docs/reference/style-guide.md``):

* four spaces per indentation level, no tabs;
* no space before `,` `;` `)` `]` `}` `.` `?`, no space after `(` `[` `.`;
* exactly one space after a comma;
* exactly one space between two words, and around binary operators;
* one trailing newline at end of file, at most one blank line in a row.
"""

from __future__ import annotations

import re

INDENT = "    "

_TOKEN = re.compile(
    r"""
    (?P<string>"(?:[^"\\]|\\.)*")
  | (?P<char>'(?:[^'\\]|\\.)*')
  | (?P<comment>(?://|\#!)[^\n]*)
  | (?P<ident>[A-Za-z_][A-Za-z0-9_]*)
  | (?P<number>\d[\d_]*(?:\.\d[\d_]*)?(?:[eE][+-]?\d+)?)
  | (?P<op>>>=|<<=|\.\.=|\.\.|\*\*|->|=>|==|!=|<=|>=|&&|\|\||<<|>>|\+=|-=|\*=|/=|%=|[-+*/%=<>!&|^~?:,;.()\[\]{}@$\\])
  | (?P<space>[ \t\r]+)
  | (?P<other>\S)
    """,
    re.VERBOSE,
)

# Immediately preceded by one of these keywords, `(` keeps its space.
_SPACED_KEYWORDS = {"if", "for", "while", "match", "return", "spawn", "await", "in", "else"}

_NO_GAP_BEFORE = {",", ";", ")", "]", ".", "?", ":"}
_NO_GAP_AFTER = {"(", "[", ".", "@", "$", "!", "..", "..="}
_OPERATORS = {
    "+", "-", "*", "/", "%", "=", "==", "!=", "<", ">", "<=", ">=", "&&", "||",
    "|", "&", "^", "~", "**", "+=", "-=", "*=", "/=", "%=", "<<", ">>", "=>", "->",
}
_UNARY_PREV = {
    None, "(", "[", "{", ",", ";", "=", "==", "!=", "+", "-", "*", "/", "%",
    "&&", "||", "!", "return", "=>", "->", ":", "in", "..", "..=", "if", "else",
    "while", "for", "match", "let", "var", "const", "<", ">", "<=", ">=", "|", "&",
    "^", "<<", ">>", "+=", "-=", "*=", "/=", "%=",
}
# A unary operator is glued to its operand, but still separated from whatever
# precedes it unless that is an opening bracket or a comma.
_TIGHT_AFTER = {"(", "[", "{", ",", "@", "$"}


def _split_comment(line: str) -> tuple[str, str]:
    """Split a physical line into (code, trailing comment) respecting strings."""
    in_string = None
    index = 0
    while index < len(line):
        ch = line[index]
        if in_string is not None:
            if ch == "\\":
                index += 2
                continue
            if ch == in_string:
                in_string = None
            index += 1
            continue
        if ch in ('"', "'"):
            in_string = ch
            index += 1
            continue
        if line.startswith("//", index) or line.startswith("#!", index):
            return line[:index], line[index:]
        index += 1
    return line, ""


def _tokens(code: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for match in _TOKEN.finditer(code):
        kind = match.lastgroup or "other"
        if kind == "space":
            continue
        out.append((kind, match.group()))
    return out


def _generic_indices(tokens: list[tuple[str, str]]) -> set[int]:
    """Indices of `<` / `>` that form a generic argument list, e.g. `identity<Int>`."""
    marks: set[int] = set()
    for start, (kind, value) in enumerate(tokens):
        if value != "<" or kind != "op":
            continue
        if start == 0:
            continue
        prev_kind, prev_value = tokens[start - 1]
        if prev_kind != "ident":
            continue
        depth = 0
        end = None
        for index in range(start, len(tokens)):
            _k, token = tokens[index]
            if token == "<":
                depth += 1
            elif token == ">":
                depth -= 1
                if depth == 0:
                    end = index
                    break
            elif token in ("(", ")", "{", "}", ";", "="):
                break
        if end is None:
            continue
        following = tokens[end + 1][1] if end + 1 < len(tokens) else None
        if following not in ("(", "{", ")", ",", "]", "->", ">", "{"):
            continue
        for index in range(start, end + 1):
            marks.add(index)
    return marks


def _format_line(code: str) -> tuple[str, int]:
    """Return the reformatted code and the net brace depth change of the line."""
    tokens = _tokens(code)
    if not tokens:
        return "", 0
    generics = _generic_indices(tokens)
    pieces: list[str] = []
    prev: tuple[str, str] | None = None
    prev_was_unary = False
    depth_delta = 0
    # Depth ignores braces inside string literals, which is why `()`/`[]`/`{}`
    # are handled at token level rather than by character count.
    for index, (kind, value) in enumerate(tokens):
        if value == "{":
            depth_delta += 1
        elif value == "}":
            depth_delta -= 1
        if prev is None:
            pieces.append(value)
            prev = (kind, value)
            continue
        prev_kind, prev_value = prev
        in_generic = index in generics or (index - 1) in generics
        gap = ""
        unary = False
        if in_generic and (value in ("<", ">") or prev_value in ("<", ">")):
            gap = ""
            if prev_value == ",":
                gap = " "
        elif kind == "op":
            if value in _NO_GAP_BEFORE:
                gap = ""
            elif value in ("(", "["):
                if prev_kind in ("ident", "number", "string", "char") and prev_value not in _SPACED_KEYWORDS:
                    gap = ""
                elif prev_value in (")", "]", "}", ".") or prev_kind in ("string", "char"):
                    gap = ""
                elif prev_value in ("(", "[", "{", ",", "@", "$"):
                    gap = ""
                else:
                    gap = " "
            elif value == "{":
                gap = "" if prev_kind == "op" and prev_value in ("(", "[", "{", "@", "$") else " "
            elif value in ("}", "]", ")"):
                gap = " "
                if prev_kind == "op" and prev_value in ("(", "[", "{"):
                    gap = ""
            elif value in ("->", "=>"):
                gap = " "
            elif value in ("+", "-", "!", "&", "*", "~") and prev_value in _UNARY_PREV:
                gap = "" if prev_value in _TIGHT_AFTER else " "
                unary = True
            elif value in ("<", ">"):
                gap = " "
            elif value in _OPERATORS:
                gap = " "
            elif value in ("..", "..="):
                gap = ""
            else:
                gap = ""
        elif kind == "comment":
            gap = "  "
        else:
            # Word, string, number, char or other punctuation.
            if prev_was_unary:
                gap = ""
            elif prev_kind == "op" and prev_value in _NO_GAP_AFTER:
                gap = ""
            elif prev_kind == "op" and prev_value == "{":
                gap = " "
            elif prev_kind == "comment":
                gap = " "
            elif prev_value in (",", ":", "..", "..="):
                gap = " "
            elif prev_value == "{":
                gap = " "
            else:
                gap = " "
        if index in generics and value == "<":
            gap = ""
        pieces.append(gap + value)
        prev = (kind, value)
        prev_was_unary = unary
    text = "".join(pieces).strip()
    return text, depth_delta


def format_source(text: str) -> str:
    """Return `text` formatted according to the FAS+ style guide."""
    if not text.strip():
        return "\n"
    out: list[str] = []
    depth = 0
    blank_run = 0
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        code, comment = _split_comment(raw)
        stripped_code = code.strip()
        # A `}` that opens the line closes the indentation level it sits in.
        leading_close = 0
        for tok in _tokens(stripped_code):
            if tok[1] == "}":
                leading_close += 1
            else:
                break
        if not stripped_code and not comment.strip():
            blank_run += 1
            if out and blank_run <= 1:
                out.append("")
            continue
        blank_run = 0
        line_indent = max(depth - leading_close, 0)
        if not stripped_code:
            out.append(INDENT * line_indent + comment.strip())
            continue
        body, delta = _format_line(stripped_code)
        if comment.strip():
            body = (body + "  " + comment.strip()).strip() if body else comment.strip()
        out.append((INDENT * line_indent + body).rstrip())
        depth = max(depth + delta, 0)
    # Trim leading/trailing blank lines, guarantee exactly one final newline.
    while out and not out[0].strip():
        out.pop(0)
    while out and not out[-1].strip():
        out.pop()
    return "\n".join(out) + "\n" if out else "\n"
