"""The FAS+ lexer.

Turns source text into a token stream. The lexer never panics: every problem is
reported as a diagnostic and lexing continues, so a user sees as many errors as
possible in a single run.
"""

from __future__ import annotations

from .diagnostics import DiagnosticBag
from .source import Span
from .tokens import KEYWORDS, RESERVED_FUTURE, Tok, Token

_OPERATORS: list[tuple[str, Tok]] = [
    # Longest first so greedy matching works.
    ("..=", Tok.DOTDOTEQ),
    ("**", Tok.STARSTAR),
    ("==", Tok.EQEQ),
    ("!=", Tok.BANGEQ),
    ("<=", Tok.LTEQ),
    (">=", Tok.GTEQ),
    ("&&", Tok.AMPAMP),
    ("||", Tok.PIPEPIPE),
    ("<<", Tok.SHL),
    (">>", Tok.SHR),
    ("+=", Tok.PLUS_EQ),
    ("-=", Tok.MINUS_EQ),
    ("*=", Tok.STAR_EQ),
    ("/=", Tok.SLASH_EQ),
    ("%=", Tok.PERCENT_EQ),
    ("&=", Tok.AMP_EQ),
    ("|=", Tok.PIPE_EQ),
    ("^=", Tok.CARET_EQ),
    ("->", Tok.ARROW),
    ("=>", Tok.FATARROW),
    ("::", Tok.COLONCOLON),
    ("..", Tok.DOTDOT),
    ("+", Tok.PLUS),
    ("-", Tok.MINUS),
    ("*", Tok.STAR),
    ("/", Tok.SLASH),
    ("%", Tok.PERCENT),
    ("=", Tok.EQ),
    ("<", Tok.LT),
    (">", Tok.GT),
    ("!", Tok.BANG),
    ("&", Tok.AMP),
    ("|", Tok.PIPE),
    ("^", Tok.CARET),
    ("~", Tok.TILDE),
    (".", Tok.DOT),
    (":", Tok.COLON),
    (",", Tok.COMMA),
    (";", Tok.SEMI),
    ("?", Tok.QUESTION),
    ("@", Tok.AT),
    ("#", Tok.HASH),
    ("(", Tok.LPAREN),
    (")", Tok.RPAREN),
    ("[", Tok.LBRACKET),
    ("]", Tok.RBRACKET),
    ("{", Tok.LBRACE),
    ("}", Tok.RBRACE),
]

_ESCAPES = {
    "n": "\n",
    "t": "\t",
    "r": "\r",
    "0": "\0",
    "\\": "\\",
    '"': '"',
    "'": "'",
    "{": "{",
    "}": "}",
    "e": "\x1b",
}


def _is_ident_start(ch: str) -> bool:
    return ch.isalpha() or ch == "_"


def _is_ident_continue(ch: str) -> bool:
    return ch.isalnum() or ch == "_"


class Lexer:
    def __init__(self, text: str, file_id: int, bag: DiagnosticBag) -> None:
        self.text = text
        self.file_id = file_id
        self.bag = bag
        self.pos = 0
        self.length = len(text)
        self.tokens: list[Token] = []
        self.pending_doc: list[str] = []
        self.pending_module_doc: list[str] = []

    # -- helpers ---------------------------------------------------------
    def _span(self, start: int, end: int | None = None) -> Span:
        return Span(self.file_id, start, self.length if end is None else end)

    def _blank_line_ahead(self) -> bool:
        """True when only whitespace remains on the current physical line."""
        index = self.pos
        while index < self.length and self.text[index] in " \t\r":
            index += 1
        return index >= self.length or self.text[index] == "\n"

    def _peek(self, offset: int = 0) -> str:
        index = self.pos + offset
        return self.text[index] if index < self.length else ""

    def _advance(self) -> str:
        ch = self.text[self.pos]
        self.pos += 1
        return ch

    def _push(self, kind: Tok, start: int, value: object = None) -> None:
        text = self.text[start : self.pos]
        doc = None
        if kind is not Tok.NEWLINE and kind is not Tok.EOF and self.pending_doc:
            # A documentation block documents the next declaration; it is
            # attached to the first significant token after it.
            doc = "\n".join(self.pending_doc)
            self.pending_doc = []
        self.tokens.append(Token(kind, text, self._span(start, self.pos), value, doc))

    def _finish_tokens(self) -> list[Token]:
        """Drop newline spam and attach doc comments to the next significant token.

        Documentation is attached here rather than while scanning because a doc
        block always sits on its own lines: the newline that follows it comes
        first in the token stream, so the attachment has to run over the final
        list.
        """
        out: list[Token] = []
        for tok in self.tokens:
            if tok.kind is Tok.NEWLINE:
                if out and out[-1].kind is Tok.NEWLINE:
                    continue
                out.append(tok)
                continue
            out.append(tok)
        return out

    # -- scanning --------------------------------------------------------
    def tokenize(self) -> list[Token]:
        tokens = self._scan_all()
        if self.pending_module_doc and tokens:
            tokens[0].module_doc = "\n".join(self.pending_module_doc)  # type: ignore[attr-defined]
        return tokens

    def _scan_all(self) -> list[Token]:
        while self.pos < self.length:
            ch = self.text[self.pos]
            if ch == "\n":
                start = self.pos
                self.pos += 1
                if self.pending_doc and self._blank_line_ahead():
                    # A blank line ends a documentation block: it documents
                    # nothing, so it is dropped rather than carried downward.
                    self.pending_doc = []
                    self.pending_module_doc = []
                self._push(Tok.NEWLINE, start)
                continue
            if ch in " \t\r":
                self.pos += 1
                continue
            if ch == "/" and self._peek(1) == "/":
                self._line_comment()
                continue
            if ch == "/" and self._peek(1) == "*":
                self._block_comment()
                continue
            if ch == "#" and self._peek(1) == "!":
                self._line_comment()
                continue
            if _is_ident_start(ch):
                self._identifier()
                continue
            if ch.isdigit():
                self._number()
                continue
            if ch == '"':
                self._string()
                continue
            if ch == "'":
                self._char()
                continue
            if self._operator():
                continue
            start = self.pos
            self.pos += 1
            self.bag.error(
                "E0001",
                f"unexpected character {ch!r}",
                self._span(start, self.pos),
                help="Remove the character, or escape it inside a string literal.",
            )
        self.tokens.append(Token(Tok.EOF, "", self._span(self.length, self.length)))
        return self._finish_tokens()

    def _line_comment(self) -> None:
        start = self.pos
        while self.pos < self.length and self.text[self.pos] != "\n":
            self.pos += 1
        comment = self.text[start : self.pos]
        if comment.startswith("//!"):
            # `//!` documents the module itself; it is attached to the module node.
            self.pending_module_doc.append(comment[3:].strip())
            self.pending_doc = []
        elif comment.startswith("///"):
            self.pending_doc.append(comment[3:].strip())
        else:
            # A plain comment ends the current documentation block.
            self.pending_doc = []
            self.pending_module_doc = []

    def _block_comment(self) -> None:
        start = self.pos
        self.pos += 2
        depth = 1
        while self.pos < self.length:
            if self.text.startswith("/*", self.pos):
                depth += 1
                self.pos += 2
            elif self.text.startswith("*/", self.pos):
                depth -= 1
                self.pos += 2
                if depth == 0:
                    return
            else:
                self.pos += 1
        self.bag.error(
            "E0002",
            "unterminated block comment",
            self._span(start, self.length),
            label="this comment is never closed",
            help="Add a matching `*/` to close the comment.",
        )

    def _identifier(self) -> None:
        start = self.pos
        while self.pos < self.length and _is_ident_continue(self.text[self.pos]):
            self.pos += 1
        word = self.text[start : self.pos]
        doc = None
        if self.pending_doc:
            doc = "\n".join(self.pending_doc)
            self.pending_doc = []
        if word in KEYWORDS:
            self.tokens.append(Token(KEYWORDS[word], word, self._span(start, self.pos), None, doc))
        elif word in RESERVED_FUTURE:
            self.bag.error(
                "E0003",
                f"`{word}` is a reserved keyword and cannot be used as a name",
                self._span(start, self.pos),
                help=f"Rename the identifier, for example `{word}_value`.",
            )
            self.tokens.append(Token(Tok.IDENT, word, self._span(start, self.pos), word, doc))
        else:
            self.tokens.append(Token(Tok.IDENT, word, self._span(start, self.pos), word, doc))

    def _number(self) -> None:
        start = self.pos
        base = 10
        if self._peek() == "0" and self._peek(1) in "xXbBoO":
            marker = self._peek(1).lower()
            base = {"x": 16, "b": 2, "o": 8}[marker]
            self.pos += 2
            digits_start = self.pos
            while self.pos < self.length and (self.text[self.pos].isalnum() or self.text[self.pos] == "_"):
                self.pos += 1
            digits = self.text[digits_start : self.pos].replace("_", "")
            try:
                value = int(digits, base)
            except ValueError:
                self.bag.error(
                    "E0004",
                    f"invalid {base}-based integer literal",
                    self._span(start, self.pos),
                    help="Check that the literal only contains valid digits for its base.",
                )
                value = 0
            self.tokens.append(Token(Tok.INT, self.text[start : self.pos], self._span(start, self.pos), value))
            return

        is_float = False
        while self.pos < self.length and (self.text[self.pos].isdigit() or self.text[self.pos] == "_"):
            self.pos += 1
        # A `.` only starts a fraction when followed by a digit (so `1..10` works).
        if self.pos < self.length and self.text[self.pos] == "." and self._peek(1).isdigit():
            is_float = True
            self.pos += 1
            while self.pos < self.length and (self.text[self.pos].isdigit() or self.text[self.pos] == "_"):
                self.pos += 1
        if self.pos < self.length and self.text[self.pos] in "eE":
            save = self.pos
            self.pos += 1
            if self.pos < self.length and self.text[self.pos] in "+-":
                self.pos += 1
            if self.pos < self.length and self.text[self.pos].isdigit():
                is_float = True
                while self.pos < self.length and self.text[self.pos].isdigit():
                    self.pos += 1
            else:
                self.pos = save
        # Type suffixes such as `42u8` or `3.5f64`.
        suffix_start = self.pos
        if self.pos < self.length and self.text[self.pos] == "f":
            self.pos += 1
            is_float = True
        while self.pos < self.length and self.text[self.pos].isalnum():
            self.pos += 1
        suffix = self.text[suffix_start : self.pos]
        literal = self.text[start : suffix_start].replace("_", "")
        if suffix and suffix not in ("i8", "i16", "i32", "i64", "u8", "u16", "u32", "u64", "f32", "f64", "f"):
            self.bag.error(
                "E0005",
                f"unknown numeric suffix `{suffix}`",
                self._span(start, self.pos),
                help="Valid suffixes are i8, i16, i32, i64, u8, u16, u32, u64, f32 and f64.",
            )
            suffix = ""
        try:
            value: object = float(literal) if is_float else int(literal)
        except ValueError:
            self.bag.error("E0006", "invalid numeric literal", self._span(start, self.pos))
            value = 0.0 if is_float else 0
        kind = Tok.FLOAT if is_float else Tok.INT
        self.tokens.append(Token(kind, self.text[start : self.pos], self._span(start, self.pos), (value, suffix or None)))

    def _escape(self, start: int) -> str | None:
        """Consume an escape sequence after a backslash already consumed."""
        if self.pos >= self.length:
            self.bag.error("E0007", "unterminated escape sequence", self._span(start, self.length))
            return None
        ch = self._advance()
        if ch in _ESCAPES:
            return _ESCAPES[ch]
        if ch == "u" and self._peek() == "{":
            self.pos += 1
            digits_start = self.pos
            while self.pos < self.length and self.text[self.pos] != "}":
                self.pos += 1
            digits = self.text[digits_start : self.pos]
            if self.pos < self.length:
                self.pos += 1
            try:
                return chr(int(digits, 16))
            except ValueError:
                self.bag.error("E0008", f"invalid unicode escape `\\u{{{digits}}}`", self._span(start, self.pos))
                return None
        self.bag.error(
            "E0009",
            f"unknown escape sequence `\\{ch}`",
            self._span(start, self.pos),
            help="Known escapes are \\n, \\t, \\r, \\0, \\\\, \\\", \\{ and \\u{XXXX}.",
        )
        return ch

    def _string(self) -> None:
        start = self.pos
        triple = self.text.startswith('"""', self.pos)
        self.pos += 3 if triple else 1
        chunks: list[str] = []
        while self.pos < self.length:
            if triple:
                if self.text.startswith('"""', self.pos):
                    self.pos += 3
                    self._push(Tok.STRING, start, "".join(chunks))
                    return
            elif self.text[self.pos] == '"':
                self.pos += 1
                self._push(Tok.STRING, start, "".join(chunks))
                return
            elif self.text[self.pos] == "\n":
                break
            ch = self._advance()
            if ch == "\\":
                escaped = self._escape(self.pos - 1)
                if escaped is not None:
                    chunks.append(escaped)
            else:
                chunks.append(ch)
        self.bag.error(
            "E0010",
            "unterminated string literal",
            self._span(start, self.pos),
            label="this string is never closed",
            help="Add a closing `\"` to end the string.",
        )
        self._push(Tok.STRING, start, "".join(chunks))

    def _char(self) -> None:
        start = self.pos
        self.pos += 1
        if self.pos >= self.length:
            self.bag.error("E0011", "unterminated character literal", self._span(start, self.pos))
            self._push(Tok.CHAR, start, "\0")
            return
        ch = self._advance()
        if ch == "\\":
            escaped = self._escape(self.pos - 1)
            ch = escaped if escaped is not None else "\0"
        if self.pos < self.length and self.text[self.pos] == "'":
            self.pos += 1
            self._push(Tok.CHAR, start, ch)
            return
        while self.pos < self.length and self.text[self.pos] != "'" and self.text[self.pos] != "\n":
            self.pos += 1
        if self.pos < self.length and self.text[self.pos] == "'":
            self.pos += 1
        self.bag.error(
            "E0012",
            "character literal must contain exactly one character",
            self._span(start, self.pos),
            help="For text with more than one character use a string literal with double quotes.",
        )
        self._push(Tok.CHAR, start, ch)

    def _operator(self) -> bool:
        for text, kind in _OPERATORS:
            if self.text.startswith(text, self.pos):
                start = self.pos
                self.pos += len(text)
                self._push(kind, start)
                return True
        return False


def tokenize(text: str, file_id: int, bag: DiagnosticBag) -> list[Token]:
    return Lexer(text, file_id, bag).tokenize()
