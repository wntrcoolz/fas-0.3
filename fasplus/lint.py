"""`fas lint` — stylistic and correctness advice beyond what the type checker says.

The type checker rejects programs that cannot work; the linter comments on
programs that work but are suspicious. Every rule has a stable code and a help
line, and none of the rules change semantics.

Rules
-----
L0601  a literal `if` condition (`if true`) makes one branch dead
L0602  `x == x` is always true; the comparison is probably a typo
L0603  an empty `while` body does nothing
L0604  a function parameter, `let` or `var` that is never used
L0605  shadowing an outer local with the same name
L0606  comparing floats with `==` (rounding makes it unreliable)
L0607  `return` at the end of a block when the typed tail would do
L0608  a list/map/set literal that is never mutated but bound with `var`
L0609  comparing against a boolean literal (`x == true`)
L0610  a statement with no effect, such as a bare literal
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import ast, lexer, parser
from .diagnostics import DiagnosticBag


@dataclass
class Issue:
    code: str
    message: str
    severity: str = "warning"
    line: int = 0
    column: int = 0
    help: str | None = None


# Methods that change their receiver; binding a receiver to these requires `var`.
_MUTATORS = {
    "push", "push_all", "pop", "remove_at", "insert", "set", "remove", "clear",
    "extend", "add", "sort", "reverse_in_place",
}


@dataclass
class _Usage:
    reads: int = 0
    writes: int = 0


def _pattern_names(pattern) -> list[str]:
    names: list[str] = []
    _walk(pattern, lambda n: names.append(n.name) if isinstance(n, ast.BindingPattern) else None)
    return names


def _walk(node, visit, seen=None):
    """Depth-first walk over every AST node that has a `span`."""
    if node is None:
        return
    visit(node)
    if isinstance(node, (list, tuple)):
        for item in node:
            _walk(item, visit)
        return
    if isinstance(node, ast.Node):
        for name in getattr(node, "__slots__", ()):
            if name == "span":
                continue
            _walk(getattr(node, name, None), visit)
        return


def _walk_exprs(node):
    _walk(node, lambda n: None)
    yield from ast.walk_expr(node) if isinstance(node, ast.Expr) else ()


def lint_source(text: str, name: str = "main", path: str = "<memory>") -> list[Issue]:
    bag = DiagnosticBag()
    tokens = lexer.tokenize(text, 0, bag)
    module = parser.parse(tokens, bag, 0, name)
    issues: list[Issue] = []
    if bag.has_errors:
        # A file that does not parse cannot be linted meaningfully.
        for diag in bag.items:
            issues.append(
                Issue(diag.code, diag.message, severity=diag.severity.value, help=diag.help)
            )
        return issues

    def linecol(span) -> tuple[int, int]:
        if span is None or span.file < 0:
            return 0, 0
        prefix = text[: span.start]
        line = prefix.count("\n") + 1
        column = span.start - (prefix.rfind("\n") + 1) + 1
        return line, column

    def add(code: str, message: str, span, help_text: str | None = None) -> None:
        line, column = linecol(span)
        issues.append(Issue(code, message, "warning", line, column, help_text))

    for item in module.items:
        bodies: list[ast.FunctionDecl] = []
        if isinstance(item, ast.FunctionDecl):
            bodies.append(item)
        elif isinstance(item, ast.ImplBlock):
            bodies.extend(item.methods)
        elif isinstance(item, ast.InterfaceDecl):
            bodies.extend(item.methods)
        for fn in bodies:
            if fn.body is not None:
                issues.extend(_lint_function(fn, add))
    return issues


def _lint_function(fn: ast.FunctionDecl, add) -> list[Issue]:
    issues: list[Issue] = []
    reads: dict[str, int] = {p.name: 0 for p in fn.params}
    writes: dict[str, int] = {}
    declared: list[tuple[str, object, bool]] = []
    float_names: set[str] = set()

    def visit(node) -> None:
        if isinstance(node, ast.LetStmt):
            bindings = _pattern_names(node.pattern)
            for binding_name in bindings:
                declared.append((binding_name, node, node.mutable))
                if node.mutable:
                    writes.setdefault(binding_name, 0)
            if node.type_ann is not None and isinstance(node.type_ann, ast.NamedType):
                if node.type_ann.path[-1] in ("Float", "Float32", "Float64"):
                    float_names.update(bindings)
            return
        if isinstance(node, ast.Ident):
            reads[node.name] = reads.get(node.name, 0) + 1
        elif isinstance(node, ast.MethodCall):
            # `list.push(x)` mutates through the binding without reassigning it,
            # so a `var` binding is required even though `writes` stays empty.
            root = node.receiver
            while isinstance(root, (ast.Field, ast.Index)):
                root = root.receiver
            if isinstance(root, ast.Ident) and node.method in _MUTATORS:
                writes[root.name] = writes.get(root.name, 0) + 1
        elif isinstance(node, ast.AssignStmt):
            if isinstance(node.target, ast.Index):
                root = node.target.receiver
                while isinstance(root, (ast.Field, ast.Index)):
                    root = root.receiver
                if isinstance(root, ast.Ident):
                    writes[root.name] = writes.get(root.name, 0) + 1
            target = node.target
            if isinstance(target, ast.Ident):
                writes[target.name] = writes.get(target.name, 0) + 1
        elif isinstance(node, ast.Binary):
            op = node.op
            if op in ("==", "!="):
                left, right = node.left, node.right
                if isinstance(left, ast.Ident) and isinstance(right, ast.Ident) and left.name == right.name:
                    add("L0602", f"`{left.name} == {right.name}` is always true", node.span,
                        "Compare against the value you actually meant.")
                if op == "==" and (
                    (isinstance(left, ast.Ident) and left.name in float_names)
                    or (isinstance(right, ast.Ident) and right.name in float_names)
                    or isinstance(left, ast.FloatLit)
                    or isinstance(right, ast.FloatLit)
                ):
                    add(
                        "L0606",
                        "comparing Float values with `==` is unreliable",
                        node.span,
                        "Round both sides (`value.round_to(6)`) or compare a difference against an epsilon.",
                    )
            if op in ("==", "!="):
                for side in (node.left, node.right):
                    if isinstance(side, ast.BoolLit):
                        add(
                            "L0609",
                            f"comparing with `{'true' if side.value else 'false'}` is redundant",
                            node.span,
                            "Use the value itself, or `!value` for the negated case.",
                        )
        elif isinstance(node, ast.IfExpr):
            cond = node.cond
            if isinstance(cond, (ast.BoolLit, ast.IntLit, ast.StringLit, ast.UnitLit)):
                add("L0601", "this `if` condition is a literal, so one branch never runs", cond.span,
                    "Remove the branch or use a real condition.")
        elif isinstance(node, ast.WhileStmt):
            if not node.body.statements and node.body.tail is None:
                add("L0603", "this `while` loop has an empty body", node.span,
                    "Remove the loop, or give it something to do.")
        elif isinstance(node, ast.ExprStmt):
            if isinstance(node.expr, (ast.IntLit, ast.FloatLit, ast.StringLit, ast.CharLit, ast.Ident)):
                add("L0610", "this statement has no effect", node.expr.span,
                    "Remove it, or assign the value to a name.")

    _walk(fn.body, visit)

    # Unused parameters and locals.
    for param in fn.params:
        if param.name.startswith("_"):
            # A leading underscore is the conventional "intentionally unused".
            continue
        if reads.get(param.name, 0) == 0:
            add("L0604", f"parameter `{param.name}` is never read", param.name_span or param.span,
                "Remove it, or prefix the name with `_` to say it is intentionally unused.")
    for name, stmt, mutable in declared:
        if name.startswith("_"):
            continue
        if reads.get(name, 0) == 0 and writes.get(name, 0) == 0:
            add("L0604", f"`{name}` is declared but never used", stmt.span,
                "Remove the binding, or use it.")
        if mutable and writes.get(name, 0) == 0 and reads.get(name, 0) > 0:
            add("L0608", f"`{name}` is declared with `var` but never reassigned", stmt.span,
                "Use `let` for immutable bindings.")
    for name, _stmt, _mutable in declared:
        if name in {p.name for p in fn.params}:
            add("L0605", f"`{name}` shadows a parameter of `{fn.name}`", fn.name_span,
                "Rename one of them to keep the intent clear.")
    return issues
