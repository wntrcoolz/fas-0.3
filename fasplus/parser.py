"""Recursive-descent parser for FAS+.

Implementation notes
--------------------
* The lexer emits ``NEWLINE`` tokens. The parser keeps a *raw* cursor (which
  sees newlines) and a *significant* cursor (which skips them). Item-level and
  expression syntax uses the significant cursor; statement boundaries call
  :meth:`Parser.end_statement`, and a few places (``else``, match arms) use the
  raw cursor to check whether a newline separates two statements.
* Blocks in expression position are parsed speculatively and then *reclassified*
  from an expression statement to a block statement when the closing ``}`` ends
  the statement.
* Errors are reported and recovered from; a failed construct never aborts the
  whole file.
"""

from __future__ import annotations

from . import ast
from .diagnostics import DiagnosticBag
from .source import Span
from .tokens import Tok, Token

_TYPE_OPEN_TOKENS = (Tok.LT, Tok.SHL)

_STMT_SEPARATORS = (Tok.NEWLINE, Tok.SEMI)

_ASSIGN_OPS = {
    Tok.EQ: "=",
    Tok.PLUS_EQ: "+=",
    Tok.MINUS_EQ: "-=",
    Tok.STAR_EQ: "*=",
    Tok.SLASH_EQ: "/=",
    Tok.PERCENT_EQ: "%=",
    Tok.AMP_EQ: "&=",
    Tok.PIPE_EQ: "|=",
    Tok.CARET_EQ: "^=",
}

_FLOW_KW = (Tok.KW_ELSE, Tok.KW_MATCH, Tok.KW_IF, Tok.KW_WHILE, Tok.KW_FOR, Tok.KW_LOOP)


class ParseError(Exception):
    """Internal signal: unwind the current construct, keep parsing elsewhere."""


class Parser:
    def __init__(self, tokens: list[Token], bag: DiagnosticBag, file_id: int) -> None:
        self.tokens = tokens
        self.bag = bag
        self.file_id = file_id
        self.raw = 0
        self.sig = 0
        # When True, `Name { ... }` is never parsed as a structure literal.
        # Used for `match`/`if`/`while` heads, where `{` opens a block.
        self.no_struct_lit = False
        # Index of the first raw token for each significant token.
        self.sig_to_raw: list[int] = []
        # For each raw token index: does the line continue (i.e. are there
        # non-NEWLINE tokens after it before a NEWLINE appears)?
        self.continues_line: list[bool] = [False] * len(tokens)
        saw_content = False
        for index in range(len(tokens) - 1, -1, -1):
            kind = tokens[index].kind
            if kind is Tok.NEWLINE or kind is Tok.EOF:
                self.continues_line[index] = False
                saw_content = False
            else:
                self.continues_line[index] = saw_content
                saw_content = True
        for index, tok in enumerate(tokens):
            if tok.kind is Tok.NEWLINE:
                continue
            self.sig_to_raw.append(index)
        self.sig_tokens = [tokens[i] for i in self.sig_to_raw]

    # ------------------------------------------------------------------
    # Cursor helpers
    # ------------------------------------------------------------------
    def peek(self, offset: int = 0) -> Token:
        index = self.sig + offset
        if index >= len(self.sig_tokens):
            return self.sig_tokens[-1]
        return self.sig_tokens[index]

    @property
    def current(self) -> Token:
        return self.peek()

    @property
    def prev(self) -> Token:
        return self.sig_tokens[max(0, self.sig - 1)]

    def at(self, kind: Tok) -> bool:
        return self.peek().kind is kind

    def at_any(self, *kinds: Tok) -> bool:
        return self.peek().kind in kinds

    def advance(self) -> Token:
        tok = self.peek()
        if self.sig < len(self.sig_tokens):
            self.sig += 1
            self.raw = self.sig_to_raw[min(self.sig, len(self.sig_to_raw) - 1)]
            if self.sig >= len(self.sig_to_raw):
                self.raw = len(self.tokens) - 1
        return tok

    def _resync_sig(self) -> None:
        """Keep the significant-token cursor aligned after raw cursor moves."""
        while self.sig < len(self.sig_to_raw) and self.sig_to_raw[self.sig] < self.raw:
            self.sig += 1

    def save(self) -> tuple[int, int]:
        return self.sig, self.raw

    def restore(self, state: tuple[int, int]) -> None:
        self.sig, self.raw = state

    def speculate(self):
        """Context manager: roll back tokens *and* diagnostics on ParseError."""
        parser = self

        class _Spec:
            def __enter__(self_inner):
                self_inner.state = parser.save()
                self_inner.diag_count = len(parser.bag.items)
                return self_inner

            def __exit__(self_inner, exc_type, exc, tb):
                if exc_type is not None:
                    parser.restore(self_inner.state)
                    del parser.bag.items[self_inner.diag_count:]
                    return exc_type is ParseError
                return False

        return _Spec()

    def skip_newlines(self) -> None:
        while self.raw < len(self.tokens) and self.tokens[self.raw].kind is Tok.NEWLINE:
            self.raw += 1

    def newline_ahead(self) -> bool:
        """True if a newline appears before the next significant token."""
        return self.raw < len(self.tokens) and self.tokens[self.raw].kind is Tok.NEWLINE

    def eat(self, kind: Tok) -> Token | None:
        if self.at(kind):
            return self.advance()
        return None

    def expect(self, kind: Tok, context: str = "") -> Token:
        if self.at(kind):
            return self.advance()
        tok = self.peek()
        where = f" while parsing {context}" if context else ""
        self.bag.error(
            "E0100",
            f"expected {kind.describe()} but found {_describe(tok)}{where}",
            tok.span,
            help=_expectation_help(kind),
        )
        raise ParseError()

    def error_at(self, code: str, message: str, tok: Token | None = None, help: str | None = None) -> None:
        tok = tok or self.peek()
        self.bag.error(code, message, tok.span, help=help)

    def end_statement(self) -> bool:
        """Consume raw token kinds up to and including the next significant token.

        This also advances over separators. Returns True if a separator was seen.
        """
        found = False
        while self.raw < len(self.tokens) and self.tokens[self.raw].kind in _STMT_SEPARATORS:
            self.raw += 1
            found = True
        self._resync_sig_to_raw()
        if self.raw < len(self.tokens) and self.sig_to_raw[min(self.sig, len(self.sig_to_raw) - 1)] < self.raw:
            # The significant cursor still points before the raw cursor.
            self._resync_sig_to_raw()
        return found

    def _resync_sig_to_raw(self) -> None:
        while self.sig < len(self.sig_to_raw) and self.sig_to_raw[self.sig] < self.raw:
            self.sig += 1
        while self.sig > 0 and self.sig_to_raw[self.sig - 1] >= self.raw:
            self.sig -= 1

    # ------------------------------------------------------------------
    # Module
    # ------------------------------------------------------------------
    def parse_module(self, name: str = "main") -> ast.Module:
        items: list[ast.Item] = []
        start = self.peek().span
        while not self.at(Tok.EOF):
            before = self.sig
            try:
                item = self.parse_item()
                if item is not None:
                    items.append(item)
            except ParseError:
                self._synchronize()
            self.end_statement()
            if self.sig == before and not self.at(Tok.EOF):
                # Guarantee progress.
                self.advance()
        module_doc = getattr(self.tokens[0], "module_doc", None) if self.tokens else None
        return ast.Module(start.merge(self.peek().span), name, items, module_doc)

    def _synchronize(self) -> None:
        depth = 0
        while not self.at(Tok.EOF):
            kind = self.peek().kind
            if kind in (Tok.LBRACE, Tok.LPAREN, Tok.LBRACKET):
                depth += 1
            elif kind in (Tok.RBRACE, Tok.RPAREN, Tok.RBRACKET):
                if depth == 0:
                    self.advance()
                    return
                depth -= 1
                self.advance()
                if depth == 0:
                    return
                continue
            self.advance()
            if depth == 0 and self.at_any(
                Tok.KW_FUNCTION, Tok.KW_STRUCT, Tok.KW_ENUM, Tok.KW_INTERFACE, Tok.KW_IMPL,
                Tok.KW_IMPORT, Tok.KW_PUB, Tok.KW_CONST, Tok.KW_TYPE, Tok.KW_EXTERN,
            ):
                return

    # ------------------------------------------------------------------
    # Items
    # ------------------------------------------------------------------
    def parse_item(self) -> ast.Item | None:
        if self.at_any(Tok.SEMI):
            self.advance()
            return None
        doc = self.peek().doc
        is_public = False
        if self.at(Tok.KW_PUB):
            self.advance()
            is_public = True
        tok = self.peek()
        kind = tok.kind
        if kind is Tok.KW_UNSAFE:
            self.advance()
            tok = self.peek()
            kind = tok.kind
        if kind in (Tok.KW_FUNCTION, Tok.KW_ASYNC):
            return self.parse_function(is_public, doc)
        if kind is Tok.KW_STRUCT:
            return self.parse_struct(is_public, doc)
        if kind is Tok.KW_ENUM:
            return self.parse_enum(is_public, doc)
        if kind is Tok.KW_INTERFACE:
            return self.parse_interface(is_public, doc)
        if kind is Tok.KW_IMPL:
            return self.parse_impl(doc)
        if kind is Tok.KW_IMPORT:
            return self.parse_import(is_public)
        if kind is Tok.KW_CONST:
            return self.parse_const(is_public)
        if kind is Tok.KW_TYPE:
            return self.parse_type_alias(is_public)
        if kind is Tok.KW_EXTERN:
            return self.parse_extern(is_public)
        self.error_at(
            "E0101",
            f"expected an item such as `function`, `struct`, `enum`, `interface` or `import`, found {_describe(tok)}",
            tok,
            help="Top-level code must live inside a function. Add `function main() { ... }` to make a program runnable.",
        )
        raise ParseError()

    def parse_function(self, is_public: bool, doc: str | None, in_interface: bool = False) -> ast.FunctionDecl:
        start = self.peek().span
        is_async = bool(self.eat(Tok.KW_ASYNC))
        is_extern = False
        extern_name = None
        if self.at(Tok.KW_EXTERN):
            self.advance()
            is_extern = True
            if self.at(Tok.STRING):
                extern_name = self.advance().value
        self.expect(Tok.KW_FUNCTION, "a function declaration")
        if is_async and self.at(Tok.KW_FUNCTION):
            self.advance()
        name_tok = self.expect(Tok.IDENT, "a function name")
        type_params = self.parse_type_params()
        self.expect(Tok.LPAREN, "the parameter list")
        params = self.parse_params()
        ret = None
        if self.eat(Tok.ARROW):
            ret = self.parse_type()
        body = None
        save = self.save()
        self.skip_newlines()
        if self.at(Tok.LBRACE):
            body = self.parse_block()
        else:
            self.restore(save)
            if in_interface or is_extern:
                pass
            else:
                self.error_at(
                    "E0102",
                    f"function `{name_tok.text}` has no body",
                    self.peek(),
                    help="Add a body with `{ ... }`, or declare the function `extern` if it is implemented natively.",
                )
                raise ParseError()
        end = body.span if body else self.prev.span
        return ast.FunctionDecl(
            span=start.merge(end),
            name=name_tok.text,
            name_span=name_tok.span,
            type_params=type_params,
            params=params,
            ret=ret,
            body=body,
            is_public=is_public,
            is_async=is_async,
            is_extern=is_extern,
            extern_name=extern_name,
            doc=doc,
        )

    def parse_type_params(self) -> list[ast.TypeParam]:
        if not self.at_any(*_TYPE_OPEN_TOKENS):
            return []
        self.advance()
        params: list[ast.TypeParam] = []
        while not self.at(Tok.GT):
            start = self.peek().span
            name = self.expect(Tok.IDENT, "a type parameter")
            bounds: list[ast.TypeExpr] = []
            if self.eat(Tok.COLON):
                bounds.append(self.parse_type())
                while self.eat(Tok.PLUS):
                    bounds.append(self.parse_type())
            params.append(ast.TypeParam(start.merge(self.prev.span), name.text, bounds))
            if not self.eat(Tok.COMMA):
                break
        self.close_angle("the type parameter list")
        return params

    def close_angle(self, context: str) -> None:
        tok = self.peek()
        if tok.kind is Tok.GT:
            self.advance()
            return
        if tok.kind is Tok.SHR:
            # Split `>>` into two closing angle brackets.
            first = Token(Tok.GT, ">", tok.span)
            second = Token(Tok.GT, ">", tok.span)
            raw_index = self.sig_to_raw[self.sig]
            self.tokens[raw_index] = first
            self.tokens.insert(raw_index + 1, second)
            self._rebuild_index(max(0, raw_index - 1))
            self.advance()
            return
        self.expect(Tok.GT, context)

    def _rebuild_index(self, from_raw: int) -> None:
        # Rebuild the significant-token mapping after mutating self.tokens.
        self.sig_tokens = []
        self.sig_to_raw = []
        for index, tok in enumerate(self.tokens):
            if tok.kind is Tok.NEWLINE:
                continue
            self.sig_to_raw.append(index)
            self.sig_tokens.append(tok)
        # Recompute cursors conservatively.
        new_sig = 0
        while new_sig < len(self.sig_to_raw) and self.sig_to_raw[new_sig] < from_raw:
            new_sig += 1
        self.sig = min(new_sig, len(self.sig_tokens) - 1)
        self.raw = self.sig_to_raw[self.sig]

    def parse_params(self) -> list[ast.Param]:
        params: list[ast.Param] = []
        self.skip_newlines()
        if self.at(Tok.RPAREN):
            self.advance()
            return params
        while True:
            self.skip_newlines()
            start = self.peek().span
            variadic = False
            if self.at(Tok.DOTDOT):
                self.advance()
                variadic = True
            name_tok = self.expect(Tok.IDENT, "a parameter name")
            type_ann = None
            if self.eat(Tok.COLON):
                type_ann = self.parse_type()
            default = None
            if self.eat(Tok.EQ):
                default = self.parse_expr()
            params.append(
                ast.Param(start.merge(self.prev.span), name_tok.text, type_ann, default, variadic, name_tok.span)
            )
            self.skip_newlines()
            if self.eat(Tok.COMMA):
                self.skip_newlines()
                if self.at(Tok.RPAREN):
                    break
                continue
            break
        self.skip_newlines()
        self.expect(Tok.RPAREN, "the parameter list")
        return params

    def _parse_fields_or_variants(self) -> list[Token]:
        """Skip to the matching brace, used for error recovery inside bodies."""
        depth = 0
        seen = []
        while not self.at(Tok.EOF):
            tok = self.peek()
            if tok.kind is Tok.LBRACE:
                depth += 1
            elif tok.kind is Tok.RBRACE:
                if depth == 0:
                    return seen
                depth -= 1
            seen.append(tok)
            self.advance()
        return seen

    def parse_struct(self, is_public: bool, doc: str | None) -> ast.StructDecl:
        start = self.advance().span
        name_tok = self.expect(Tok.IDENT, "a structure name")
        type_params = self.parse_type_params()
        self.expect(Tok.LBRACE, "the structure body")
        fields: list[ast.FieldDecl] = []
        while True:
            self.end_statement()
            if self.at(Tok.RBRACE) or self.at(Tok.EOF):
                break
            field_doc = self.peek().doc
            field_public = bool(self.eat(Tok.KW_PUB))
            fname = self.expect(Tok.IDENT, "a field name")
            self.expect(Tok.COLON, "the field type")
            ftype = self.parse_type()
            fields.append(
                ast.FieldDecl(fname.span.merge(ftype.span), fname.text, ftype, field_public, fname.span, field_doc)
            )
            self.eat(Tok.COMMA)
        self.expect(Tok.RBRACE, "the structure body")
        return ast.StructDecl(
            start.merge(self.prev.span), name_tok.text, name_tok.span, type_params, fields, is_public, doc
        )

    def parse_enum(self, is_public: bool, doc: str | None) -> ast.EnumDecl:
        start = self.advance().span
        name_tok = self.expect(Tok.IDENT, "an enumeration name")
        type_params = self.parse_type_params()
        self.expect(Tok.LBRACE, "the enumeration body")
        variants: list[ast.EnumVariant] = []
        while True:
            self.end_statement()
            if self.at(Tok.RBRACE) or self.at(Tok.EOF):
                break
            variant_doc = self.peek().doc
            vname = self.expect(Tok.IDENT, "a variant name")
            payload: list[ast.TypeExpr] = []
            if self.eat(Tok.LPAREN):
                while not self.at(Tok.RPAREN):
                    payload.append(self.parse_type())
                    if not self.eat(Tok.COMMA):
                        break
                self.expect(Tok.RPAREN, "the variant payload")
            variants.append(
                ast.EnumVariant(vname.span.merge(self.prev.span), vname.text, vname.span, payload, variant_doc)
            )
            self.eat(Tok.COMMA)
        self.expect(Tok.RBRACE, "the enumeration body")
        return ast.EnumDecl(
            start.merge(self.prev.span), name_tok.text, name_tok.span, type_params, variants, is_public, doc
        )

    def parse_interface(self, is_public: bool, doc: str | None) -> ast.InterfaceDecl:
        start = self.advance().span
        name_tok = self.expect(Tok.IDENT, "an interface name")
        type_params = self.parse_type_params()
        self.expect(Tok.LBRACE, "the interface body")
        methods: list[ast.FunctionDecl] = []
        while True:
            self.end_statement()
            if self.at(Tok.RBRACE) or self.at(Tok.EOF):
                break
            mdoc = self.peek().doc
            self.eat(Tok.KW_PUB)
            methods.append(self.parse_function(True, mdoc, in_interface=True))
        self.expect(Tok.RBRACE, "the interface body")
        return ast.InterfaceDecl(
            start.merge(self.prev.span), name_tok.text, name_tok.span, type_params, methods, is_public, doc
        )

    def parse_impl(self, doc: str | None) -> ast.ImplBlock:
        start = self.advance().span
        type_params = self.parse_type_params()
        first = self.parse_path()
        target_args: list[ast.TypeExpr] = []
        if type_params and self.at_any(*_TYPE_OPEN_TOKENS):
            # `impl<T> Stack<T> { ... }`: skip the target's own type arguments.
            self.advance()
            while True:
                target_args.append(self.parse_type())
                if not self.eat(Tok.COMMA):
                    break
            self.close_angle("the implementation target")
        if self.at(Tok.KW_WHERE):
            self.advance()
            self.parse_type()
            while self.eat(Tok.COMMA):
                self.parse_type()
        interface = None
        target = first
        if self.at(Tok.KW_FOR):
            # `impl Interface for Type { ... }`: the interface comes first.
            self.advance()
            target = self.parse_path()
            interface = ast.NamedType(start, first, [])
        self.expect(Tok.LBRACE, "the implementation body")
        methods: list[ast.FunctionDecl] = []
        while True:
            self.end_statement()
            if self.at(Tok.RBRACE) or self.at(Tok.EOF):
                break
            mdoc = self.peek().doc
            public = bool(self.eat(Tok.KW_PUB))
            methods.append(self.parse_function(public, mdoc))
        self.expect(Tok.RBRACE, "the implementation body")
        return ast.ImplBlock(start.merge(self.prev.span), target, type_params, interface, methods, doc)

    def parse_import(self, is_public: bool) -> ast.ImportDecl:
        start = self.advance().span
        names: list[str] = []
        alias = None
        if self.at(Tok.LBRACE):
            self.advance()
            while not self.at(Tok.RBRACE):
                names.append(self.expect(Tok.IDENT, "an imported name").text)
                if not self.eat(Tok.COMMA):
                    break
            self.expect(Tok.RBRACE, "the selective import list")
            path = self._parse_import_path()
        else:
            path = self._parse_import_path()
            if self.at(Tok.KW_AS):
                self.advance()
                alias = self.expect(Tok.IDENT, "an import alias").text
            # `import std.fs as fs`
            if self.raw < len(self.tokens) and self.tokens[self.raw].kind is Tok.KW_AS:
                self.skip_newlines()
                self.advance()
                alias = self.expect(Tok.IDENT, "an import alias").text
        return ast.ImportDecl(start.merge(self.prev.span), path, alias, names, is_public)

    def parse_const(self, is_public: bool) -> ast.ConstDecl:
        start = self.advance().span
        name_tok = self.expect(Tok.IDENT, "a constant name")
        type_ann = None
        if self.eat(Tok.COLON):
            type_ann = self.parse_type()
        self.expect(Tok.EQ, "the constant value")
        value = self.parse_expr()
        return ast.ConstDecl(start.merge(value.span), name_tok.text, type_ann, value, is_public, name_tok.span)

    def _parse_import_path(self) -> list[str]:
        """Import paths may use keywords as segments: `std.async`, `std.type`."""
        segments = [self.advance().text]
        while self.at(Tok.DOT) and self.peek(1).kind in (Tok.IDENT, Tok.KW_ASYNC, Tok.KW_TYPE, Tok.KW_MATCH):
            self.advance()
            segments.append(self.advance().text)
        return segments

    def parse_type_alias(self, is_public: bool) -> ast.TypeAlias:
        start = self.advance().span
        name = self.expect(Tok.IDENT, "a type alias name").text
        type_params = self.parse_type_params()
        self.expect(Tok.EQ, "the aliased type")
        target = self.parse_type()
        return ast.TypeAlias(start.merge(target.span), name, type_params, target, is_public)

    def parse_extern(self, is_public: bool) -> ast.ExternFunction:
        start = self.advance().span
        extern_name = ""
        if self.at(Tok.STRING):
            extern_name = self.advance().value
        self.expect(Tok.KW_FUNCTION, "an extern declaration")
        name = self.expect(Tok.IDENT, "the extern function name").text
        self.expect(Tok.LPAREN, "the parameter list")
        params = self.parse_params()
        ret = None
        if self.eat(Tok.ARROW):
            ret = self.parse_type()
        return ast.ExternFunction(start.merge(self.prev.span), name, params, ret, extern_name or name, is_public)

    # ------------------------------------------------------------------
    # Statements
    # ------------------------------------------------------------------
    def parse_block(self) -> ast.Block:
        start = self.expect(Tok.LBRACE, "a block")
        statements: list[ast.Stmt] = []
        while True:
            self.end_statement()
            if self.at(Tok.RBRACE) or self.at(Tok.EOF):
                break
            before = self.sig
            try:
                statements.append(self.parse_statement())
            except ParseError:
                self._synchronize_statement()
            if self.sig == before and not self.at(Tok.RBRACE):
                self.advance()
        self.expect(Tok.RBRACE, "a block")
        block = ast.Block(start.span.merge(self.prev.span), statements, None)
        return _extract_tail(block)

    def _synchronize_statement(self) -> None:
        depth = 0
        while not self.at(Tok.EOF):
            kind = self.peek().kind
            if kind is Tok.LBRACE:
                depth += 1
            elif kind is Tok.RBRACE:
                if depth == 0:
                    return
                depth -= 1
                self.advance()
                if depth == 0:
                    self.end_statement()
                    return
                continue
            self.advance()
            if depth == 0 and self.newline_ahead() and not self.at_any(*_FLOW_KW):
                return

    def parse_statement(self) -> ast.Stmt:
        tok = self.peek()
        kind = tok.kind
        if kind in (Tok.KW_LET, Tok.KW_VAR, Tok.KW_CONST):
            return self.parse_let()
        if kind is Tok.KW_WHILE:
            return self.parse_while()
        if kind is Tok.KW_FOR:
            return self.parse_for()
        if kind is Tok.KW_LOOP:
            return self.parse_loop_statement()
        if kind is Tok.KW_RETURN:
            return self.parse_return()
        if kind is Tok.KW_BREAK:
            self.advance()
            return ast.BreakStmt(tok.span, None)
        if kind is Tok.KW_CONTINUE:
            self.advance()
            return ast.ContinueStmt(tok.span, None)
        if kind is Tok.IDENT and tok.text == "assert":
            # `assert condition` reads better than `assert(condition)`; both
            # compile to the same builtin call, so the statement form parses the
            # rest of the line as the condition.
            self.advance()
            condition = self.parse_expr()
            callee = ast.Ident(tok.span, tok.text)
            return ast.ExprStmt(tok.span.merge(condition.span), ast.Call(tok.span.merge(condition.span), callee, [condition], []))

        expr = self.parse_expr()
        # Assignment is a statement, never an expression.
        if self.peek().kind in _ASSIGN_OPS:
            op_tok = self.advance()
            value = self.parse_expr()
            return ast.AssignStmt(expr.span.merge(value.span), expr, _ASSIGN_OPS[op_tok.kind], value)
        return ast.ExprStmt(expr.span, expr)

    def _parse_head_expr(self) -> ast.Expr:
        """Parse an expression that is followed by a `{ ... }` body."""
        previous = self.no_struct_lit
        self.no_struct_lit = True
        try:
            return self.parse_expr()
        finally:
            self.no_struct_lit = previous

    def parse_let(self) -> ast.LetStmt:
        kw = self.advance()
        mutable = kw.kind is Tok.KW_VAR
        is_const = kw.kind is Tok.KW_CONST
        pattern = self.parse_pattern(binding_only=True)
        type_ann = None
        if self.eat(Tok.COLON):
            type_ann = self.parse_type()
        init = None
        if self.eat(Tok.EQ):
            init = self.parse_expr()
        elif not is_const:
            self.error_at(
                "E0104",
                "this variable has no initial value",
                pattern.span,
                help="FAS+ has no implicit default values; write `let name = value`.",
            )
        return ast.LetStmt(kw.span.merge(self.prev.span), pattern, type_ann, init, mutable, is_const)

    def parse_while(self) -> ast.WhileStmt:
        start = self.advance()
        cond = self._parse_head_expr()
        self.skip_newlines()
        body = self.parse_block()
        return ast.WhileStmt(start.span.merge(body.span), cond, body)

    def parse_for(self) -> ast.ForStmt:
        start = self.advance()
        pattern = self.parse_pattern(binding_only=True)
        self.expect(Tok.KW_IN, "a for loop")
        iterable = self._parse_head_expr()
        self.skip_newlines()
        body = self.parse_block()
        return ast.ForStmt(start.span.merge(body.span), pattern, iterable, body)

    def parse_loop_statement(self) -> ast.LoopStmt:
        start = self.advance()
        body = self.parse_block()
        return ast.LoopStmt(start.span.merge(body.span), body)

    def parse_return(self) -> ast.ReturnStmt:
        start = self.advance()
        value = None
        if not self.newline_ahead() and not self.at_any(Tok.SEMI, Tok.RBRACE, Tok.EOF):
            value = self.parse_expr()
        return ast.ReturnStmt(start.span.merge(self.prev.span), value)

    # ------------------------------------------------------------------
    # Patterns
    # ------------------------------------------------------------------
    def parse_pattern(self, binding_only: bool = False) -> ast.Pattern:
        first = self._parse_single_pattern(binding_only)
        if not binding_only and self.at(Tok.PIPE):
            alternatives = [first]
            while self.eat(Tok.PIPE):
                alternatives.append(self._parse_single_pattern(binding_only))
            return ast.OrPattern(first.span.merge(self.prev.span), alternatives)
        return first

    def _parse_single_pattern(self, binding_only: bool) -> ast.Pattern:
        tok = self.peek()
        kind = tok.kind
        if kind is Tok.IDENT and tok.text == "_":
            self.advance()
            return ast.WildcardPattern(tok.span)
        if kind is Tok.KW_SELF:
            self.advance()
            return ast.BindingPattern(tok.span, "self")
        if kind is Tok.IDENT:
            self.advance()
            segments = [tok]
            while self.at(Tok.DOT) and self.peek(1).kind is Tok.IDENT and self.continues_line[self.sig_to_raw[self.sig]]:
                self.advance()
                segments.append(self.advance())
            if len(segments) == 1 and not self.at(Tok.LPAREN) and not self.at(Tok.LBRACE):
                return ast.BindingPattern(tok.span, tok.text)
            path = [s.text for s in segments]
            if self.at(Tok.LPAREN):
                self.advance()
                args: list[ast.Pattern] = []
                while not self.at(Tok.RPAREN):
                    args.append(self.parse_pattern())
                    if not self.eat(Tok.COMMA):
                        break
                self.expect(Tok.RPAREN, "a variant pattern")
                return ast.VariantPattern(tok.span.merge(self.prev.span), path, args)
            if self.at(Tok.LBRACE):
                self.advance()
                fields: list[tuple[str, ast.Pattern]] = []
                has_rest = False
                while not self.at(Tok.RBRACE):
                    self.end_statement()
                    if self.at(Tok.RBRACE):
                        break
                    if self.at(Tok.DOTDOT):
                        self.advance()
                        has_rest = True
                    else:
                        fname = self.expect(Tok.IDENT, "a field pattern")
                        if self.eat(Tok.COLON):
                            fields.append((fname.text, self.parse_pattern()))
                        else:
                            fields.append((fname.text, ast.BindingPattern(fname.span, fname.text)))
                    if not self.eat(Tok.COMMA):
                        break
                self.expect(Tok.RBRACE, "a structure pattern")
                return ast.StructPattern(tok.span.merge(self.prev.span), path, fields, has_rest)
            return ast.VariantPattern(segments[0].span.merge(segments[-1].span), path, [])
        if kind is Tok.INT:
            self.advance()
            value, suffix = tok.value
            if self.at_any(Tok.DOTDOT, Tok.DOTDOTEQ):
                inclusive = self.advance().kind is Tok.DOTDOTEQ
                hi = self.parse_expr(9)
                lo_lit = ast.IntLit(tok.span, value, suffix)
                return ast.RangePattern(tok.span.merge(hi.span), lo_lit, hi, inclusive)
            return ast.LiteralPattern(tok.span, value, "int")
        if kind is Tok.FLOAT:
            self.advance()
            return ast.LiteralPattern(tok.span, tok.value[0], "float")
        if kind is Tok.STRING:
            self.advance()
            return ast.LiteralPattern(tok.span, tok.value, "string")
        if kind is Tok.CHAR:
            self.advance()
            return ast.LiteralPattern(tok.span, tok.value, "char")
        if kind in (Tok.KW_TRUE, Tok.KW_FALSE):
            self.advance()
            return ast.LiteralPattern(tok.span, kind is Tok.KW_TRUE, "bool")
        if kind is Tok.MINUS:
            self.advance()
            num = self.peek()
            if num.kind in (Tok.INT, Tok.FLOAT):
                self.advance()
                value = num.value[0]
                kind_name = "int" if num.kind is Tok.INT else "float"
                return ast.LiteralPattern(tok.span.merge(num.span), -value, kind_name)
            self.error_at("E0105", "expected a number after `-` in a pattern", num)
            raise ParseError()
        if kind is Tok.LPAREN:
            self.advance()
            elems = []
            while not self.at(Tok.RPAREN):
                elems.append(self.parse_pattern())
                if not self.eat(Tok.COMMA):
                    break
            self.expect(Tok.RPAREN, "a tuple pattern")
            if len(elems) == 1:
                return elems[0]
            return ast.TuplePattern(tok.span.merge(self.prev.span), elems)
        if kind is Tok.LBRACKET:
            self.advance()
            elems = []
            has_rest = False
            while not self.at(Tok.RBRACKET):
                if self.at(Tok.DOTDOT):
                    self.advance()
                    has_rest = True
                else:
                    elems.append(self.parse_pattern())
                if not self.eat(Tok.COMMA):
                    break
            self.expect(Tok.RBRACKET, "a list pattern")
            return ast.ListPattern(tok.span.merge(self.prev.span), elems, has_rest)
        self.error_at(
            "E0106",
            f"expected a pattern, found {_describe(tok)}",
            tok,
            help='Patterns are literals (`0`, `"text"`), names that bind values, `_`, or variants such as `Color.Red`.',
        )
        raise ParseError()

    # ------------------------------------------------------------------
    # Types
    # ------------------------------------------------------------------
    def parse_type(self) -> ast.TypeExpr:
        start = self.peek().span
        tok = self.peek()
        kind = tok.kind
        if kind is Tok.LBRACKET:
            self.advance()
            elem = self.parse_type()
            size = None
            if self.eat(Tok.SEMI):
                size_tok = self.expect(Tok.INT, "an array size")
                size = size_tok.value[0]
            self.expect(Tok.RBRACKET, "an array type")
            return ast.ArrayType(start.merge(self.prev.span), elem, size)
        if kind is Tok.LBRACE:
            self.advance()
            first = self.parse_type()
            if self.eat(Tok.COLON):
                value = self.parse_type()
                self.expect(Tok.RBRACE, "a map type")
                return ast.MapType(start.merge(self.prev.span), first, value)
            self.expect(Tok.RBRACE, "a set type")
            return ast.SetType(start.merge(self.prev.span), first)
        if kind is Tok.LPAREN:
            self.advance()
            elems: list[ast.TypeExpr] = []
            while not self.at(Tok.RPAREN):
                elems.append(self.parse_type())
                if not self.eat(Tok.COMMA):
                    break
            self.expect(Tok.RPAREN, "a tuple type")
            if not elems:
                return ast.NamedType(start.merge(self.prev.span), ["Unit"])
            if len(elems) == 1:
                return elems[0]
            return ast.TupleType(start.merge(self.prev.span), elems)
        if kind is Tok.KW_FUNCTION:
            self.advance()
            self.expect(Tok.LPAREN, "a function type")
            params: list[ast.TypeExpr] = []
            while not self.at(Tok.RPAREN):
                params.append(self.parse_type())
                if not self.eat(Tok.COMMA):
                    break
            self.expect(Tok.RPAREN, "a function type")
            ret = None
            if self.eat(Tok.ARROW):
                ret = self.parse_type()
            return ast.FuncType(start.merge(self.prev.span), params, ret)
        if kind is Tok.KW_SELF:
            self.advance()
            return ast.SelfType(tok.span)
        if kind is Tok.IDENT:
            path = self.parse_path()
            args: list[ast.TypeExpr] = []
            if self.at_any(*_TYPE_OPEN_TOKENS):
                save = self.save()
                try:
                    self.advance()
                    while True:
                        args.append(self.parse_type())
                        if not self.eat(Tok.COMMA):
                            break
                    self.close_angle("the type arguments")
                except ParseError:
                    self.restore(save)
                    args = []
            node = ast.NamedType(start.merge(self.prev.span), path, args)
            if self.eat(Tok.QUESTION):
                return ast.OptionalType(start.merge(self.prev.span), node)
            return node
        self.error_at(
            "E0107",
            f"expected a type, found {_describe(tok)}",
            tok,
            help="Types include `Int`, `String`, `Bool`, `[Int]` (list), `[Int; 3]` (array), `{String: Int}` (map) and `T?` (optional).",
        )
        raise ParseError()

    def parse_path(self) -> list[str]:
        if self.at(Tok.KW_ASYNC):
            # `async` is both a modifier and (for `import std.async`) a name.
            segments = [self.advance().text]
        else:
            segments = [self.expect(Tok.IDENT, "a name").text]
        while self.at(Tok.DOT) and self.peek(1).kind is Tok.IDENT:
            self.advance()
            segments.append(self.advance().text)
        return segments

    # ------------------------------------------------------------------
    # Expressions
    # ------------------------------------------------------------------
    _BINARY: dict[Tok, tuple[int, str]] = {
        Tok.PIPEPIPE: (1, "||"),
        Tok.AMPAMP: (2, "&&"),
        Tok.PIPE: (3, "|"),
        Tok.CARET: (4, "^"),
        Tok.AMP: (5, "&"),
        Tok.EQEQ: (6, "=="),
        Tok.BANGEQ: (6, "!="),
        Tok.LT: (7, "<"),
        Tok.LTEQ: (7, "<="),
        Tok.GT: (7, ">"),
        Tok.GTEQ: (7, ">="),
        Tok.DOTDOT: (8, ".."),
        Tok.DOTDOTEQ: (8, "..="),
        Tok.SHL: (9, "<<"),
        Tok.SHR: (9, ">>"),
        Tok.PLUS: (10, "+"),
        Tok.MINUS: (10, "-"),
        Tok.STAR: (11, "*"),
        Tok.SLASH: (11, "/"),
        Tok.PERCENT: (11, "%"),
        Tok.STARSTAR: (13, "**"),
    }

    def parse_expr(self, min_prec: int = 0) -> ast.Expr:
        left = self.parse_unary()
        while True:
            tok = self.peek()
            kind = tok.kind
            if kind is Tok.KW_AS:
                if 12 < min_prec:
                    break
                self.advance()
                target = self.parse_type()
                left = ast.Cast(left.span.merge(target.span), left, target)
                continue
            info = self._BINARY.get(kind)
            if info is None:
                break
            prec, op = info
            if prec < min_prec:
                break
            self.advance()
            if op in ("..", "..="):
                nxt = self.peek().kind
                if nxt in (
                    Tok.RPAREN, Tok.RBRACKET, Tok.RBRACE, Tok.COMMA, Tok.NEWLINE,
                    Tok.EOF, Tok.SEMI, Tok.LBRACE, Tok.KW_ELSE,
                ):
                    left = ast.RangeExpr(left.span.merge(tok.span), left, None, op == "..=")
                    continue
                right = self.parse_expr(prec + 1)
                left = ast.RangeExpr(left.span.merge(right.span), left, right, op == "..=")
                continue
            # `**` is right associative.
            next_prec = prec if op == "**" else prec + 1
            right = self.parse_expr(next_prec)
            left = ast.Binary(left.span.merge(right.span), op, left, right)
        return left

    def parse_unary(self) -> ast.Expr:
        tok = self.peek()
        kind = tok.kind
        if kind in (Tok.BANG, Tok.MINUS, Tok.PLUS, Tok.TILDE):
            self.advance()
            operand = self.parse_unary()
            if kind is Tok.PLUS:
                return operand
            op = {Tok.BANG: "!", Tok.MINUS: "-", Tok.TILDE: "~"}[kind]
            return ast.Unary(tok.span.merge(operand.span), op, operand)
        if kind is Tok.KW_AWAIT:
            self.advance()
            value = self.parse_unary()
            return ast.AwaitExpr(tok.span.merge(value.span), value)
        if kind is Tok.KW_SPAWN:
            self.advance()
            value = self.parse_unary()
            return ast.SpawnExpr(tok.span.merge(value.span), value)
        return self.parse_postfix()

    def parse_postfix(self) -> ast.Expr:
        expr = self.parse_primary()
        # A structure literal may follow a dotted path or a generic reference,
        # for example `collections.Stack<Int> { items: [] }`.
        if (
            isinstance(expr, (ast.PathExpr, ast.GenericRef))
            and self.at(Tok.LBRACE)
            and not self.no_struct_lit
            and self._looks_like_struct_literal()
        ):
            path: list[str] = list(expr.segments) if isinstance(expr, ast.PathExpr) else []
            start = expr.span
            inner = expr
            if isinstance(expr, ast.GenericRef) and isinstance(expr.target, ast.Ident):
                path = [expr.target.name]
                inner = expr.target
            elif isinstance(expr, ast.GenericRef) and isinstance(expr.target, ast.PathExpr):
                path = list(expr.target.segments)
                inner = expr.target
            if path:
                fields = self._parse_struct_literal_fields()
                expr = ast.StructLit(
                    start.merge(self.prev.span), path, inner.span, fields, expr.type_args
                )
        while True:
            tok = self.peek()
            kind = tok.kind
            if kind is Tok.DOT:
                if self.peek(1).kind in (Tok.INT, Tok.FLOAT):
                    # Tuple element access: `pair.0`, `pair.1`. The lexer reads
                    # `pair.0.1` as a float literal, so split a float token into
                    # its two positional components when that happens.
                    self.advance()
                    index_tok = self.advance()
                    raw = index_tok.text
                    if "." in raw and not raw.lower().startswith("0x"):
                        first, _, second = raw.partition(".")
                        expr = ast.Index(
                            expr.span.merge(index_tok.span), expr, ast.IntLit(index_tok.span, int(first))
                        )
                        expr = ast.Index(
                            expr.span.merge(index_tok.span), expr, ast.IntLit(index_tok.span, int(second))
                        )
                        continue
                    value = index_tok.value[0] if isinstance(index_tok.value, tuple) else int(raw.replace("_", ""))
                    index = ast.IntLit(index_tok.span, int(value))
                    expr = ast.Index(expr.span.merge(index_tok.span), expr, index)
                    continue
                if self.peek(1).kind is not Tok.IDENT:
                    break
                self.advance()
                name_tok = self.advance()
                type_args = self._try_type_args()
                if self.at(Tok.LPAREN):
                    args = self.parse_call_args()
                    expr = ast.MethodCall(
                        expr.span.merge(self.prev.span), expr, name_tok.text, args, type_args or [], name_tok.span
                    )
                elif (
                    isinstance(expr, (ast.Ident, ast.PathExpr))
                    and self.at(Tok.LBRACE)
                    and not self.no_struct_lit
                    and self._looks_like_struct_literal()
                ):
                    # `module.Type<Args> { field: value }`
                    path = [expr.name] if isinstance(expr, ast.Ident) else list(expr.segments)
                    path.append(name_tok.text)
                    start = expr.span
                    fields = self._parse_struct_literal_fields()
                    expr = ast.StructLit(
                        start.merge(self.prev.span), path, name_tok.span, fields, type_args or []
                    )
                elif type_args:
                    # `Type<Args>.method(...)`: keep the type arguments so the
                    # call knows which instantiation it targets.
                    member = ast.Field(expr.span.merge(name_tok.span), expr, name_tok.text, name_tok.span)
                    expr = ast.GenericRef(member.span, member, type_args)
                else:
                    expr = ast.Field(expr.span.merge(name_tok.span), expr, name_tok.text, name_tok.span)
                continue
            if kind is Tok.LPAREN:
                args = self.parse_call_args()
                expr = ast.Call(expr.span.merge(self.prev.span), expr, args)
                continue
            if kind is Tok.LBRACKET:
                self.advance()
                index = self.parse_expr()
                self.expect(Tok.RBRACKET, "an index expression")
                expr = ast.Index(expr.span.merge(self.prev.span), expr, index)
                continue
            if kind is Tok.QUESTION:
                self.advance()
                expr = ast.TryPropagate(expr.span.merge(tok.span), expr)
                continue
            break
        return expr

    def _try_type_args(self) -> list[ast.TypeExpr] | None:
        if not self.at_any(*_TYPE_OPEN_TOKENS):
            return None
        args: list[ast.TypeExpr] = []
        with self.speculate() as spec:
            self.advance()
            while True:
                args.append(self.parse_type())
                if not self.eat(Tok.COMMA):
                    break
            self.close_angle("the type arguments")
            if not self.at_any(Tok.LPAREN, Tok.LBRACE, Tok.DOT):
                raise ParseError()
        return args

    def _is_lambda_head(self) -> bool:
        """True when the upcoming tokens start `() =>` or `(a: Int, b) =>`."""
        index = self.sig
        tokens = self.sig_tokens
        if index >= len(tokens) or tokens[index].kind is not Tok.LPAREN:
            return False
        depth = 0
        while index < len(tokens):
            kind = tokens[index].kind
            if kind is Tok.LPAREN:
                depth += 1
            elif kind is Tok.RPAREN:
                depth -= 1
                if depth == 0:
                    return index + 1 < len(tokens) and tokens[index + 1].kind is Tok.FATARROW
            elif kind is Tok.EOF:
                return False
            index += 1
        return False

    def parse_call_args(self) -> list[ast.Expr]:
        self.expect(Tok.LPAREN, "the argument list")
        self._resync_sig()
        args: list[ast.Expr] = []
        self.skip_newlines()
        while not self.at(Tok.RPAREN):
            self.skip_newlines()
            if self._is_lambda_head():
                args.append(self.parse_lambda())
            elif self.peek().kind is Tok.IDENT and self.peek(1).kind is Tok.EQ and self.peek(2).kind is not Tok.EQ:
                name_tok = self.advance()
                self.advance()
                value = self.parse_expr()
                args.append(ast.NamedArg(name_tok.span.merge(value.span), name_tok.text, value))
            else:
                args.append(self.parse_expr())
            self.skip_newlines()
            if not self.eat(Tok.COMMA):
                break
            self.skip_newlines()
        self.skip_newlines()
        self.expect(Tok.RPAREN, "the argument list")
        return args

    def parse_primary(self) -> ast.Expr:
        tok = self.peek()
        kind = tok.kind
        if kind is Tok.INT:
            self.advance()
            value, suffix = tok.value
            return ast.IntLit(tok.span, value, suffix)
        if kind is Tok.FLOAT:
            self.advance()
            value, suffix = tok.value
            return ast.FloatLit(tok.span, value, suffix)
        if kind is Tok.STRING:
            self.advance()
            return ast.StringLit(tok.span, tok.value)
        if kind is Tok.CHAR:
            self.advance()
            return ast.CharLit(tok.span, tok.value)
        if kind is Tok.KW_TRUE:
            self.advance()
            return ast.BoolLit(tok.span, True)
        if kind is Tok.KW_FALSE:
            self.advance()
            return ast.BoolLit(tok.span, False)
        if kind is Tok.KW_SELF:
            self.advance()
            return ast.SelfExpr(tok.span)
        if kind is Tok.LPAREN:
            if self._is_lambda_head():
                return self.parse_lambda()
            return self._parse_paren_or_tuple()
        if kind is Tok.LBRACKET:
            return self._parse_list_literal()
        if kind is Tok.KW_ASYNC and self.peek(1).kind is Tok.DOT:
            # `std.async` is imported as `async`, which collides with the keyword.
            return self._parse_module_path_expr()
        if kind is Tok.LBRACE:
            return self.parse_brace_expr()
        if kind is Tok.KW_IF:
            return self.parse_if()
        if kind is Tok.KW_MATCH:
            return self.parse_match()
        if kind is Tok.KW_LOOP:
            self.bag.error(
                "E0110",
                "`loop` is a statement, not an expression",
                tok.span,
                help="Write `loop { ... }` as a statement, or use `while` when a condition is involved.",
            )
            raise ParseError()
        if kind is Tok.KW_FUNCTION:
            return self.parse_lambda()
        if kind is Tok.KW_ASYNC:
            self.advance()
            if self.at(Tok.KW_FUNCTION):
                return self.parse_lambda()
            value = self.parse_unary()
            return ast.SpawnExpr(tok.span.merge(value.span), value)
        if kind is Tok.IDENT:
            return self._parse_identifier_expr()
        self.error_at("E0108", f"expected an expression, found {_describe(tok)}", tok, help=_EXPR_HELP)
        raise ParseError()

    def _parse_paren_or_tuple(self) -> ast.Expr:
        tok = self.advance()
        self.skip_newlines()
        if self.at(Tok.RPAREN):
            self.advance()
            return ast.UnitLit(tok.span.merge(self.prev.span))
        # Parenthesised lambda parameter list: `(a, b) => ...`
        params = None
        with self.speculate():
            params = self._try_paren_lambda_params()
        if params is not None:
            return self.parse_arrow_lambda(tok.span, params)
        first = self.parse_expr()
        self.skip_newlines()
        if self.at(Tok.COMMA):
            elems = [first]
            while self.eat(Tok.COMMA):
                self.skip_newlines()
                if self.at(Tok.RPAREN):
                    break
                elems.append(self.parse_expr())
                self.skip_newlines()
            self.skip_newlines()
            self.expect(Tok.RPAREN, "a tuple")
            return ast.TupleLit(tok.span.merge(self.prev.span), elems)
        self.skip_newlines()
        self.expect(Tok.RPAREN, "a parenthesised expression")
        return first

    def _try_paren_lambda_params(self) -> list[ast.Param] | None:
        """After `(`, try to parse `params) =>`; restore on failure."""
        params: list[ast.Param] = []
        while not self.at(Tok.RPAREN):
            start = self.peek().span
            name = self.expect(Tok.IDENT, "an anonymous function parameter")
            type_ann = None
            if self.eat(Tok.COLON):
                type_ann = self.parse_type()
            params.append(ast.Param(start.merge(self.prev.span), name.text, type_ann, None, False, name.span))
            if not self.eat(Tok.COMMA):
                break
        self.expect(Tok.RPAREN, "the anonymous function parameters")
        self.skip_newlines()
        if not self.at(Tok.FATARROW):
            raise ParseError()
        return params

    def parse_arrow_lambda(self, start: Span, params: list[ast.Param]) -> ast.Lambda:
        self.expect(Tok.FATARROW, "an anonymous function")
        self.skip_newlines()
        if self.at(Tok.LBRACE):
            body: ast.Expr = self.parse_block_expression()
        else:
            body = self.parse_expr()
        return ast.Lambda(start.merge(body.span), params, None, body)

    def parse_brace_expr(self) -> ast.Expr:
        tok = self.peek()
        if self.peek(1).kind is Tok.RBRACE:
            # `{}` is the empty map literal (an empty block would be `{ () }`).
            self.advance()
            self.advance()
            return ast.MapLit(tok.span.merge(self.prev.span), [])
        if self._looks_like_map():
            self.advance()
            entries: list[tuple[ast.Expr, ast.Expr]] = []
            self.skip_newlines()
            while not self.at(Tok.RBRACE):
                self.skip_newlines()
                key = self.parse_expr()
                self.expect(Tok.COLON, "a map entry")
                value = self.parse_expr()
                entries.append((key, value))
                self.skip_newlines()
                if not self.eat(Tok.COMMA):
                    break
                self.skip_newlines()
            self.expect(Tok.RBRACE, "a map literal")
            return ast.MapLit(tok.span.merge(self.prev.span), entries)
        if self._looks_like_set():
            self.advance()
            elems: list[ast.Expr] = []
            self.skip_newlines()
            while not self.at(Tok.RBRACE):
                self.skip_newlines()
                elems.append(self.parse_expr())
                self.skip_newlines()
                if not self.eat(Tok.COMMA):
                    break
                self.skip_newlines()
            self.expect(Tok.RBRACE, "a set literal")
            if not elems:
                # `{}` is the empty map; an empty set needs a type ascription.
                return ast.MapLit(tok.span.merge(self.prev.span), [])
            return ast.SetLit(tok.span.merge(self.prev.span), elems)
        return self.parse_block_expression()

    def _looks_like_set(self) -> bool:
        """A brace group with a top-level comma and no colon is a set literal."""
        depth = 0
        raw = self.raw
        saw_comma = False
        while raw < len(self.tokens):
            kind = self.tokens[raw].kind
            if kind in (Tok.LBRACE, Tok.LPAREN, Tok.LBRACKET):
                depth += 1
            elif kind in (Tok.RBRACE, Tok.RPAREN, Tok.RBRACKET):
                depth -= 1
                if depth == 0:
                    return saw_comma
            elif kind is Tok.COMMA and depth == 1:
                saw_comma = True
            elif kind is Tok.EOF:
                return False
            raw += 1
        return False

    def _looks_like_map(self) -> bool:
        # Scan the whole brace group on this line for a top-level `:`.
        depth = 0
        raw = self.raw
        while raw < len(self.tokens):
            kind = self.tokens[raw].kind
            if kind in (Tok.LBRACE, Tok.LPAREN, Tok.LBRACKET):
                depth += 1
            elif kind in (Tok.RBRACE, Tok.RPAREN, Tok.RBRACKET):
                depth -= 1
                if depth == 0:
                    return False
            elif kind is Tok.COLON and depth == 1:
                return True
            elif kind is Tok.EOF:
                return False
            raw += 1
        return False

    def parse_block_expression(self) -> ast.Block:
        """A block used as a value; `{ }` is the empty unit block."""
        if self.at(Tok.LBRACE) and self.peek(1).kind is Tok.RBRACE:
            start = self.advance()
            self.advance()
            return ast.Block(start.span.merge(self.prev.span), [], None)
        return self.parse_block()

    def _parse_list_literal(self) -> ast.Expr:
        tok = self.advance()
        elems: list[ast.Expr] = []
        self.skip_newlines()
        while not self.at(Tok.RBRACKET):
            self.skip_newlines()
            elems.append(self.parse_expr())
            self.skip_newlines()
            if not self.eat(Tok.COMMA):
                break
            self.skip_newlines()
        self.skip_newlines()
        self.expect(Tok.RBRACKET, "a list literal")
        return ast.ListLit(tok.span.merge(self.prev.span), elems)

    def _parse_module_path_expr(self) -> ast.Expr:
        start = self.advance()
        segments = [start.text]
        spans = [start.span]
        while self.at(Tok.DOT) and self.peek(1).kind is Tok.IDENT:
            self.advance()
            tok = self.advance()
            segments.append(tok.text)
            spans.append(tok.span)
        return ast.PathExpr(start.span.merge(spans[-1]), segments, spans)

    def _parse_identifier_expr(self) -> ast.Expr:
        tok = self.advance()
        if self.at(Tok.FATARROW):
            self.advance()
            self.skip_newlines()
            body = self.parse_expr()
            param = ast.Param(tok.span, tok.text, None, None, False, tok.span)
            return ast.Lambda(tok.span.merge(body.span), [param], None, body)
        type_args = self._try_type_args()
        if not self.no_struct_lit and self.at(Tok.LBRACE) and self._looks_like_struct_literal():
            fields = self._parse_struct_literal_fields()
            return ast.StructLit(tok.span.merge(self.prev.span), [tok.text], tok.span, fields, type_args or [])
        base: ast.Expr = ast.Ident(tok.span, tok.text)
        if type_args:
            return ast.GenericRef(base.span, base, type_args)
        return base

    def _line_continues_after_dot(self) -> bool:
        """Allow `a.b` even when a newline follows the dot (line continuation)."""
        return True

    def _looks_like_struct_literal(self) -> bool:
        # `Name { field: value }` or `Name { field }` followed by a token that can
        # continue an expression, and containing `:` or ending the statement.
        raw = self.raw
        while raw < len(self.tokens) and self.tokens[raw].kind is Tok.NEWLINE:
            raw += 1
        if raw >= len(self.tokens) or self.tokens[raw].kind is not Tok.LBRACE:
            return False
        depth = 0
        has_colon = False
        index = raw
        while index < len(self.tokens):
            kind = self.tokens[index].kind
            if kind in (Tok.LBRACE, Tok.LPAREN, Tok.LBRACKET):
                depth += 1
            elif kind in (Tok.RBRACE, Tok.RPAREN, Tok.RBRACKET):
                depth -= 1
                if depth == 0:
                    nxt = index + 1
                    while nxt < len(self.tokens) and self.tokens[nxt].kind is Tok.NEWLINE:
                        nxt += 1
                    if nxt >= len(self.tokens):
                        return has_colon
                    after = self.tokens[nxt].kind
                    if after in (
                        Tok.SEMI, Tok.EOF, Tok.RBRACE, Tok.KW_ELSE, Tok.COMMA, Tok.RPAREN,
                        Tok.RBRACKET, Tok.NEWLINE, Tok.KW_MATCH, Tok.DOT,
                    ):
                        return has_colon
                    return True
            elif kind is Tok.COLON and depth == 1:
                has_colon = True
            elif kind is Tok.EOF:
                return has_colon
            index += 1
        return has_colon

    def _parse_struct_literal_fields(self) -> list[ast.FieldInit]:
        self.expect(Tok.LBRACE, "a structure literal")
        fields: list[ast.FieldInit] = []
        self.skip_newlines()
        while not self.at(Tok.RBRACE):
            self.skip_newlines()
            name_tok = self.peek()
            if name_tok.kind is Tok.IDENT and self.peek(1).kind is Tok.COLON:
                self.advance()
                self.advance()
                value = self.parse_expr()
                fields.append(ast.FieldInit(name_tok.span.merge(value.span), name_tok.text, value, name_tok.span))
            elif name_tok.kind is Tok.IDENT:
                self.advance()
                value = ast.Ident(name_tok.span, name_tok.text)
                fields.append(ast.FieldInit(name_tok.span, name_tok.text, value, name_tok.span))
            else:
                self.error_at("E0109", f"expected a field name, found {_describe(name_tok)}", name_tok)
                raise ParseError()
            self.skip_newlines()
            if not self.eat(Tok.COMMA):
                break
            self.skip_newlines()
        self.skip_newlines()
        self.expect(Tok.RBRACE, "a structure literal")
        return fields

    def parse_if(self) -> ast.IfExpr:
        start = self.advance()
        self.skip_newlines()
        cond = self._parse_head_expr()
        self.skip_newlines()
        then_block = self.parse_block()
        else_branch: ast.Expr | None = None
        save = self.save()
        self.skip_newlines()
        if self.at(Tok.KW_ELSE):
            self.advance()
            self.skip_newlines()
            if self.at(Tok.KW_IF):
                else_branch = self.parse_if()
            else:
                else_branch = self.parse_block_expression()
        else:
            self.restore(save)
        end = else_branch.span if else_branch else then_block.span
        return ast.IfExpr(start.span.merge(end), cond, then_block, else_branch)

    def parse_match(self) -> ast.MatchExpr:
        start = self.advance()
        subject = self._parse_head_expr()
        self.skip_newlines()
        self.expect(Tok.LBRACE, "a match body")
        arms: list[ast.MatchArm] = []
        while True:
            self.end_statement()
            if self.at(Tok.RBRACE) or self.at(Tok.EOF):
                break
            pat_start = self.peek().span
            pattern = self.parse_pattern()
            guard = None
            if self.at(Tok.KW_IF):
                self.advance()
                guard = self.parse_expr()
            self.expect(Tok.FATARROW, "a match arm")
            self.skip_newlines()
            if self.at(Tok.LBRACE):
                body: ast.Expr = self.parse_block_expression()
            else:
                body = self.parse_expr()
            arms.append(ast.MatchArm(pat_start.merge(body.span), pattern, guard, body))
            self.eat(Tok.COMMA)
        self.expect(Tok.RBRACE, "a match body")
        return ast.MatchExpr(start.span.merge(self.prev.span), subject, arms)

    def parse_lambda(self) -> ast.Lambda:
        start = self.peek()
        self.expect(Tok.LPAREN, "the anonymous function parameters")
        params = self.parse_params()
        ret = None
        if self.eat(Tok.ARROW):
            ret = self.parse_type()
        # `(a, b) => expr` and `(a, b) -> Type { ... }` are both lambdas.
        self.eat(Tok.FATARROW)
        self.skip_newlines()
        body: ast.Expr
        if self.at(Tok.LBRACE):
            body = self.parse_block_expression()
        else:
            body = self.parse_expr()
        return ast.Lambda(start.span.merge(body.span), params, ret, body)


def _extract_tail(block: ast.Block) -> ast.Block:
    """Move a trailing expression statement into the block's tail slot."""
    if block.statements and block.tail is None:
        last = block.statements[-1]
        if isinstance(last, ast.ExprStmt):
            block.statements.pop()
            block.tail = last.expr
    return block


def _describe(tok: Token) -> str:
    if tok.kind is Tok.EOF:
        return "the end of the file"
    if tok.kind is Tok.NEWLINE:
        return "a line break"
    if tok.kind is Tok.IDENT:
        return f"`{tok.text}`"
    return tok.kind.describe()


_EXPR_HELP = (
    "An expression is a literal (`42`, `\"text\"`), a name, a call (`f(x)`), "
    "an operator expression (`a + b`), `if`, `match`, or a block `{ ... }`."
)


def _expectation_help(kind: Tok) -> str:
    if kind is Tok.RBRACE:
        return "Every `{` needs a matching `}`."
    if kind is Tok.RPAREN:
        return "Check for a missing `)` earlier in this expression."
    if kind is Tok.COLON:
        return "Put `:` between a name and its type, for example `let count: Int = 0`."
    if kind is Tok.FATARROW:
        return "A match arm is written `pattern => expression`."
    return "Check the syntax just before this position."


def parse(tokens: list[Token], bag: DiagnosticBag, file_id: int, name: str = "main") -> ast.Module:
    return Parser(tokens, bag, file_id).parse_module(name)
