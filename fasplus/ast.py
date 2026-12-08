"""Abstract syntax tree for FAS+.

Every node carries a :class:`Span`. Nodes are plain dataclasses so that tools
(formatter, LSP, documentation generator) can pattern-match over them easily.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .source import Span


# --------------------------------------------------------------------------
# Base classes
# --------------------------------------------------------------------------
@dataclass(slots=True)
class Node:
    span: Span


@dataclass(slots=True)
class TypeExpr(Node):
    pass


@dataclass(slots=True)
class Expr(Node):
    pass


@dataclass(slots=True)
class Stmt(Node):
    pass


@dataclass(slots=True)
class Pattern(Node):
    pass


@dataclass(slots=True)
class Item(Node):
    pass


# --------------------------------------------------------------------------
# Types
# --------------------------------------------------------------------------
@dataclass(slots=True)
class NamedType(TypeExpr):
    path: list[str]
    args: list[TypeExpr] = field(default_factory=list)


@dataclass(slots=True)
class OptionalType(TypeExpr):
    inner: TypeExpr


@dataclass(slots=True)
class ListType(TypeExpr):
    elem: TypeExpr


@dataclass(slots=True)
class ArrayType(TypeExpr):
    elem: TypeExpr
    size: int | None


@dataclass(slots=True)
class MapType(TypeExpr):
    key: TypeExpr
    value: TypeExpr


@dataclass(slots=True)
class SetType(TypeExpr):
    elem: TypeExpr


@dataclass(slots=True)
class TupleType(TypeExpr):
    elems: list[TypeExpr]


@dataclass(slots=True)
class FuncType(TypeExpr):
    params: list[TypeExpr]
    ret: TypeExpr | None


@dataclass(slots=True)
class SelfType(TypeExpr):
    pass


# --------------------------------------------------------------------------
# Patterns
# --------------------------------------------------------------------------
@dataclass(slots=True)
class WildcardPattern(Pattern):
    pass


@dataclass(slots=True)
class BindingPattern(Pattern):
    name: str
    mutable: bool = False


@dataclass(slots=True)
class LiteralPattern(Pattern):
    value: object
    literal_kind: str  # "int" | "float" | "string" | "char" | "bool"


@dataclass(slots=True)
class RangePattern(Pattern):
    lo: Expr
    hi: Expr
    inclusive: bool


@dataclass(slots=True)
class VariantPattern(Pattern):
    path: list[str]
    args: list[Pattern] = field(default_factory=list)


@dataclass(slots=True)
class TuplePattern(Pattern):
    elems: list[Pattern]


@dataclass(slots=True)
class ListPattern(Pattern):
    elems: list[Pattern]
    has_rest: bool = False


@dataclass(slots=True)
class StructPattern(Pattern):
    path: list[str]
    fields: list[tuple[str, Pattern]]
    has_rest: bool = False


@dataclass(slots=True)
class OrPattern(Pattern):
    alternatives: list[Pattern]


# --------------------------------------------------------------------------
# Expressions
# --------------------------------------------------------------------------
@dataclass(slots=True)
class IntLit(Expr):
    value: int
    suffix: str | None = None


@dataclass(slots=True)
class FloatLit(Expr):
    value: float
    suffix: str | None = None


@dataclass(slots=True)
class StringLit(Expr):
    value: str


@dataclass(slots=True)
class StringInterp(Expr):
    parts: list["Expr"]  # StringLit and arbitrary expressions


@dataclass(slots=True)
class CharLit(Expr):
    value: str


@dataclass(slots=True)
class BoolLit(Expr):
    value: bool


@dataclass(slots=True)
class UnitLit(Expr):
    pass


@dataclass(slots=True)
class Ident(Expr):
    name: str


@dataclass(slots=True)
class SelfExpr(Expr):
    pass


@dataclass(slots=True)
class PathExpr(Expr):
    """A multi-segment path such as ``std.math.pi`` or ``Color.Red``."""

    segments: list[str]
    segment_spans: list[Span] = field(default_factory=list)


@dataclass(slots=True)
class Unary(Expr):
    op: str
    operand: Expr


@dataclass(slots=True)
class Binary(Expr):
    op: str
    left: Expr
    right: Expr


@dataclass(slots=True)
class GenericRef(Expr):
    """A generic function/type reference used as a value: ``identity<Int>``."""

    target: Expr
    type_args: list[TypeExpr]


@dataclass(slots=True)
class NamedArg(Expr):
    name: str
    value: Expr


@dataclass(slots=True)
class Call(Expr):
    callee: Expr
    args: list[Expr]
    type_args: list[TypeExpr] = field(default_factory=list)


@dataclass(slots=True)
class MethodCall(Expr):
    receiver: Expr
    method: str
    args: list[Expr]
    type_args: list[TypeExpr] = field(default_factory=list)
    method_span: Span = field(default_factory=lambda: Span(-1, 0, 0))


@dataclass(slots=True)
class Field(Expr):
    receiver: Expr
    name: str
    name_span: Span = field(default_factory=lambda: Span(-1, 0, 0))


@dataclass(slots=True)
class Index(Expr):
    receiver: Expr
    index: Expr


@dataclass(slots=True)
class RangeExpr(Expr):
    lo: Expr | None
    hi: Expr | None
    inclusive: bool


@dataclass(slots=True)
class IfExpr(Expr):
    cond: Expr
    then_block: "Block"
    else_branch: Expr | None  # Block or IfExpr


@dataclass(slots=True)
class MatchArm(Node):
    pattern: Pattern
    guard: Expr | None
    body: Expr


@dataclass(slots=True)
class MatchExpr(Expr):
    subject: Expr
    arms: list[MatchArm]


@dataclass(slots=True)
class Block(Expr):
    statements: list[Stmt]
    tail: Expr | None = None


@dataclass(slots=True)
class ListLit(Expr):
    elems: list[Expr]
    elem_type: TypeExpr | None = None


@dataclass(slots=True)
class TupleLit(Expr):
    elems: list[Expr]


@dataclass(slots=True)
class FieldInit(Node):
    name: str
    value: Expr
    name_span: Span = field(default_factory=lambda: Span(-1, 0, 0))


@dataclass(slots=True)
class StructLit(Expr):
    path: list[str]
    path_span: Span = field(default_factory=lambda: Span(-1, 0, 0))
    fields: list[FieldInit] = field(default_factory=list)
    type_args: list[TypeExpr] = field(default_factory=list)


@dataclass(slots=True)
class MapLit(Expr):
    entries: list[tuple[Expr, Expr]]


@dataclass(slots=True)
class SetLit(Expr):
    elems: list[Expr]


@dataclass(slots=True)
class Lambda(Expr):
    params: list["Param"]
    ret: TypeExpr | None
    body: Expr


@dataclass(slots=True)
class AwaitExpr(Expr):
    value: Expr


@dataclass(slots=True)
class SpawnExpr(Expr):
    value: Expr


@dataclass(slots=True)
class Cast(Expr):
    value: Expr
    target: TypeExpr


@dataclass(slots=True)
class TryPropagate(Expr):
    """Postfix ``?`` on ``Result``/``Optional`` values."""

    value: Expr


# --------------------------------------------------------------------------
# Statements
# --------------------------------------------------------------------------
@dataclass(slots=True)
class LetStmt(Stmt):
    pattern: Pattern
    type_ann: TypeExpr | None
    init: Expr | None
    mutable: bool = False
    is_const: bool = False


@dataclass(slots=True)
class ExprStmt(Stmt):
    expr: Expr


@dataclass(slots=True)
class AssignStmt(Stmt):
    target: Expr
    op: str  # "=", "+=", ...
    value: Expr


@dataclass(slots=True)
class WhileStmt(Stmt):
    cond: Expr
    body: Block


@dataclass(slots=True)
class ForStmt(Stmt):
    pattern: Pattern
    iterable: Expr
    body: Block
    label: str | None = None


@dataclass(slots=True)
class LoopStmt(Stmt):
    body: Block
    label: str | None = None


@dataclass(slots=True)
class ReturnStmt(Stmt):
    value: Expr | None


@dataclass(slots=True)
class BreakStmt(Stmt):
    label: str | None = None


@dataclass(slots=True)
class ContinueStmt(Stmt):
    label: str | None = None


# --------------------------------------------------------------------------
# Items
# --------------------------------------------------------------------------
@dataclass(slots=True)
class Param(Node):
    name: str
    type_ann: TypeExpr | None
    default: Expr | None = None
    variadic: bool = False
    name_span: Span = field(default_factory=lambda: Span(-1, 0, 0))


@dataclass(slots=True)
class TypeParam(Node):
    name: str
    bounds: list[TypeExpr] = field(default_factory=list)


@dataclass(slots=True)
class FunctionDecl(Item):
    name: str
    name_span: Span = field(default_factory=lambda: Span(-1, 0, 0))
    type_params: list[TypeParam] = field(default_factory=list)
    params: list[Param] = field(default_factory=list)
    ret: TypeExpr | None = None
    body: Block | None = None
    is_public: bool = False
    is_async: bool = False
    is_extern: bool = False
    extern_name: str | None = None
    doc: str | None = None


@dataclass(slots=True)
class FieldDecl(Node):
    name: str
    type_ann: TypeExpr
    is_public: bool = False
    name_span: Span = field(default_factory=lambda: Span(-1, 0, 0))
    doc: str | None = None


@dataclass(slots=True)
class StructDecl(Item):
    name: str
    name_span: Span = field(default_factory=lambda: Span(-1, 0, 0))
    type_params: list[TypeParam] = field(default_factory=list)
    fields: list[FieldDecl] = field(default_factory=list)
    is_public: bool = False
    doc: str | None = None


@dataclass(slots=True)
class EnumVariant(Node):
    name: str
    name_span: Span = field(default_factory=lambda: Span(-1, 0, 0))
    payload: list[TypeExpr] = field(default_factory=list)
    doc: str | None = None


@dataclass(slots=True)
class EnumDecl(Item):
    name: str
    name_span: Span = field(default_factory=lambda: Span(-1, 0, 0))
    type_params: list[TypeParam] = field(default_factory=list)
    variants: list[EnumVariant] = field(default_factory=list)
    is_public: bool = False
    doc: str | None = None


@dataclass(slots=True)
class InterfaceDecl(Item):
    name: str
    name_span: Span = field(default_factory=lambda: Span(-1, 0, 0))
    type_params: list[TypeParam] = field(default_factory=list)
    methods: list[FunctionDecl] = field(default_factory=list)
    is_public: bool = False
    doc: str | None = None


@dataclass(slots=True)
class ImplBlock(Item):
    target: list[str]
    type_params: list[TypeParam] = field(default_factory=list)
    interface: TypeExpr | None = None
    methods: list[FunctionDecl] = field(default_factory=list)
    doc: str | None = None


@dataclass(slots=True)
class ImportDecl(Item):
    path: list[str]
    alias: str | None = None
    names: list[str] = field(default_factory=list)  # selective import
    is_public: bool = False


@dataclass(slots=True)
class ConstDecl(Item):
    name: str
    type_ann: TypeExpr | None
    value: Expr
    is_public: bool = False
    name_span: Span = field(default_factory=lambda: Span(-1, 0, 0))


@dataclass(slots=True)
class TypeAlias(Item):
    name: str
    type_params: list[TypeParam]
    target: TypeExpr
    is_public: bool = False


@dataclass(slots=True)
class ExternFunction(Item):
    name: str
    params: list[Param]
    ret: TypeExpr | None
    extern_name: str
    is_public: bool = False


@dataclass(slots=True)
class Module(Node):
    name: str
    items: list[Item]
    doc: str | None = None


# --------------------------------------------------------------------------
# Visitor helpers
# --------------------------------------------------------------------------
def walk_expr(expr: Expr):
    """Yield ``expr`` and all nested expressions (pre-order)."""
    yield expr
    for child in iter_expr_children(expr):
        yield from walk_expr(child)


def iter_expr_children(expr: Expr):
    if isinstance(expr, Unary):
        yield expr.operand
    elif isinstance(expr, Binary):
        yield expr.left
        yield expr.right
    elif isinstance(expr, Call):
        yield expr.callee
        yield from expr.args
    elif isinstance(expr, MethodCall):
        yield expr.receiver
        yield from expr.args
    elif isinstance(expr, Field):
        yield expr.receiver
    elif isinstance(expr, Index):
        yield expr.receiver
        yield expr.index
    elif isinstance(expr, RangeExpr):
        if expr.lo is not None:
            yield expr.lo
        if expr.hi is not None:
            yield expr.hi
    elif isinstance(expr, IfExpr):
        yield expr.cond
        yield expr.then_block
        if expr.else_branch is not None:
            yield expr.else_branch
    elif isinstance(expr, MatchExpr):
        yield expr.subject
        for arm in expr.arms:
            if arm.guard is not None:
                yield arm.guard
            yield arm.body
    elif isinstance(expr, Block):
        for stmt in expr.statements:
            yield from iter_stmt_exprs(stmt)
        if expr.tail is not None:
            yield expr.tail
    elif isinstance(expr, ListLit):
        yield from expr.elems
    elif isinstance(expr, TupleLit):
        yield from expr.elems
    elif isinstance(expr, StructLit):
        for init in expr.fields:
            yield init.value
    elif isinstance(expr, MapLit):
        for key, value in expr.entries:
            yield key
            yield value
    elif isinstance(expr, SetLit):
        yield from expr.elems
    elif isinstance(expr, Lambda):
        yield expr.body
    elif isinstance(expr, (AwaitExpr, SpawnExpr, Cast, TryPropagate)):
        yield expr.value
    elif isinstance(expr, GenericRef):
        yield expr.target
    elif isinstance(expr, NamedArg):
        yield expr.value
    elif isinstance(expr, StringInterp):
        yield from expr.parts


def iter_stmt_exprs(stmt: Stmt):
    if isinstance(stmt, LetStmt):
        if stmt.init is not None:
            yield stmt.init
    elif isinstance(stmt, ExprStmt):
        yield stmt.expr
    elif isinstance(stmt, AssignStmt):
        yield stmt.target
        yield stmt.value
    elif isinstance(stmt, WhileStmt):
        yield stmt.cond
        yield stmt.body
    elif isinstance(stmt, ForStmt):
        yield stmt.iterable
        yield stmt.body
    elif isinstance(stmt, LoopStmt):
        yield stmt.body
    elif isinstance(stmt, ReturnStmt):
        if stmt.value is not None:
            yield stmt.value
