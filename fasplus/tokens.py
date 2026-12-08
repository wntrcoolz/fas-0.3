"""Token definitions for the FAS+ language."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from .source import Span


class Tok(str, Enum):
    """Token kinds. The value is a stable, human readable name."""

    EOF = "end of file"
    NEWLINE = "newline"
    IDENT = "identifier"
    INT = "integer literal"
    FLOAT = "float literal"
    STRING = "string literal"
    CHAR = "character literal"

    # Keywords
    KW_FUNCTION = "function"
    KW_LET = "let"
    KW_VAR = "var"
    KW_CONST = "const"
    KW_STRUCT = "struct"
    KW_ENUM = "enum"
    KW_INTERFACE = "interface"
    KW_IMPL = "impl"
    KW_IMPORT = "import"
    KW_AS = "as"
    KW_IF = "if"
    KW_ELSE = "else"
    KW_FOR = "for"
    KW_IN = "in"
    KW_WHILE = "while"
    KW_LOOP = "loop"
    KW_BREAK = "break"
    KW_CONTINUE = "continue"
    KW_RETURN = "return"
    KW_MATCH = "match"
    KW_TRUE = "true"
    KW_FALSE = "false"
    KW_SELF = "self"
    KW_ASYNC = "async"
    KW_AWAIT = "await"
    KW_SPAWN = "spawn"
    KW_UNSAFE = "unsafe"
    KW_EXTERN = "extern"
    KW_TYPE = "type"
    KW_PUB = "pub"
    KW_WHERE = "where"

    # Operators and punctuation
    PLUS = "+"
    MINUS = "-"
    STAR = "*"
    SLASH = "/"
    PERCENT = "%"
    STARSTAR = "**"
    EQ = "="
    EQEQ = "=="
    BANGEQ = "!="
    LT = "<"
    LTEQ = "<="
    GT = ">"
    GTEQ = ">="
    AMPAMP = "&&"
    PIPEPIPE = "||"
    BANG = "!"
    AMP = "&"
    PIPE = "|"
    CARET = "^"
    TILDE = "~"
    SHL = "<<"
    SHR = ">>"
    PLUS_EQ = "+="
    MINUS_EQ = "-="
    STAR_EQ = "*="
    SLASH_EQ = "/="
    PERCENT_EQ = "%="
    AMP_EQ = "&="
    PIPE_EQ = "|="
    CARET_EQ = "^="
    DOT = "."
    DOTDOT = ".."
    DOTDOTEQ = "..="
    ARROW = "->"
    FATARROW = "=>"
    COLONCOLON = "::"
    COLON = ":"
    COMMA = ","
    SEMI = ";"
    QUESTION = "?"
    AT = "@"
    HASH = "#"
    LPAREN = "("
    RPAREN = ")"
    LBRACKET = "["
    RBRACKET = "]"
    LBRACE = "{"
    RBRACE = "}"

    def describe(self) -> str:
        if self.value.isalpha() or " " in self.value:
            return f"`{self.value}`"
        return f"`{self.value}`"


KEYWORDS: dict[str, Tok] = {
    "function": Tok.KW_FUNCTION,
    "fn": Tok.KW_FUNCTION,
    "let": Tok.KW_LET,
    "var": Tok.KW_VAR,
    "const": Tok.KW_CONST,
    "struct": Tok.KW_STRUCT,
    "enum": Tok.KW_ENUM,
    "interface": Tok.KW_INTERFACE,
    "impl": Tok.KW_IMPL,
    "import": Tok.KW_IMPORT,
    "as": Tok.KW_AS,
    "if": Tok.KW_IF,
    "else": Tok.KW_ELSE,
    "for": Tok.KW_FOR,
    "in": Tok.KW_IN,
    "while": Tok.KW_WHILE,
    "loop": Tok.KW_LOOP,
    "break": Tok.KW_BREAK,
    "continue": Tok.KW_CONTINUE,
    "return": Tok.KW_RETURN,
    "match": Tok.KW_MATCH,
    "true": Tok.KW_TRUE,
    "false": Tok.KW_FALSE,
    "self": Tok.KW_SELF,
    "async": Tok.KW_ASYNC,
    "await": Tok.KW_AWAIT,
    "spawn": Tok.KW_SPAWN,
    "unsafe": Tok.KW_UNSAFE,
    "extern": Tok.KW_EXTERN,
    "type": Tok.KW_TYPE,
    "pub": Tok.KW_PUB,
    "where": Tok.KW_WHERE,
}

# Words that are reserved even though the current grammar does not use them yet.
RESERVED_FUTURE = {
    "trait",
    "object",
    "macro",
    "yield",
    "move",
    "box",
    "defer",
}


@dataclass(slots=True)
class Token:
    kind: Tok
    text: str
    span: Span
    value: object = None
    doc: str | None = None
    module_doc: str | None = None

    def is_kw(self, kind: Tok) -> bool:
        return self.kind is kind

    def __repr__(self) -> str:  # pragma: no cover
        return f"Token({self.kind.name}, {self.text!r})"
