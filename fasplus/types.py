"""The FAS+ type system: type representations, unification and display.

Types are hash-consed interned values (:class:`Ty`). Every type expression is
represented by an integer id managed by :class:`TypeStore`, which keeps the
representation compact and makes equality checks a simple integer comparison.

Primitive types:

    Int Int8 Int16 Int32 Int64 UInt8 UInt16 UInt32 UInt64
    Float Float32 Float64 Bool String Char Unit

Composite constructors are interned too, so `[Int]` has exactly one type id no
matter how often it appears.
"""

from __future__ import annotations

from .ast import TypeExpr


class TyKind:
    UNIT = "Unit"
    INT = "Int"
    FLOAT = "Float"
    BOOL = "Bool"
    STRING = "String"
    CHAR = "Char"
    NEVER = "!"  # bottom type: expression never produces a value
    ERROR = "<error>"
    ANY = "Any"  # top type: accepted by parametric builtins such as print

    INT_TYPES = {"Int", "Int8", "Int16", "Int32", "Int64"}
    UINT_TYPES = {"UInt8", "UInt16", "UInt32", "UInt64"}
    FLOAT_TYPES = {"Float", "Float32", "Float64"}
    NUMERIC = INT_TYPES | UINT_TYPES | FLOAT_TYPES
    PRIMITIVES = NUMERIC | {UNIT, BOOL, STRING, CHAR, NEVER}


class Ty:
    """An interned type. Compare with ``==`` / ``hash`` or ``.id``."""

    __slots__ = ("id", "kind", "name", "args", "payload")

    def __init__(self, id: int, kind: str, name: str = "", args: tuple = (), payload=None) -> None:
        self.id = id
        self.kind = kind
        self.name = name
        self.args = args
        self.payload = payload

    def __repr__(self) -> str:
        return f"Ty({self.id}, {self.name})"

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Ty) and other.id == self.id

    def __hash__(self) -> int:
        return hash(self.id)

    # -- queries ---------------------------------------------------------
    @property
    def is_type_var(self) -> bool:
        return self.kind in ("var", "self")

    @property
    def is_numeric(self) -> bool:
        return self.name in TyKind.NUMERIC

    @property
    def is_integer(self) -> bool:
        return self.name in TyKind.INT_TYPES or self.name in TyKind.UINT_TYPES

    @property
    def is_float(self) -> bool:
        return self.name in TyKind.FLOAT_TYPES

    @property
    def is_error(self) -> bool:
        return self.name == TyKind.ERROR or self.kind == "error"

    @property
    def is_never(self) -> bool:
        return self.kind == "never" or self.name == "!"


class TypeStore:
    """Creates and interns :class:`Ty` values."""

    def __init__(self) -> None:
        self._types: list[Ty] = []
        self._by_key: dict[tuple, int] = {}
        self.unit = self.make_builtin(TyKind.UNIT)
        self.int = self.make_builtin(TyKind.INT)
        self.int8 = self.make_builtin("Int8")
        self.int16 = self.make_builtin("Int16")
        self.int32 = self.make_builtin("Int32")
        self.int64 = self.make_builtin("Int64")
        self.uint8 = self.make_builtin("UInt8")
        self.uint16 = self.make_builtin("UInt16")
        self.uint32 = self.make_builtin("UInt32")
        self.uint64 = self.make_builtin("UInt64")
        self.float = self.make_builtin(TyKind.FLOAT)
        self.float32 = self.make_builtin("Float32")
        self.float64 = self.make_builtin("Float64")
        self.bool = self.make_builtin(TyKind.BOOL)
        self.string = self.make_builtin(TyKind.STRING)
        self.char = self.make_builtin(TyKind.CHAR)
        self.never = self.make_builtin(TyKind.NEVER)
        self.error = self.make_builtin(TyKind.ERROR)
        self.any = self.make_builtin(TyKind.ANY)
        self._next_var = 0

    # -- construction ----------------------------------------------------
    def make_builtin(self, name: str) -> Ty:
        key = ("builtin", name)
        if key in self._by_key:
            return self._types[self._by_key[key]]
        ty = Ty(len(self._types), "builtin", name)
        self._types.append(ty)
        self._by_key[key] = ty.id
        return ty

    def _intern(self, key: tuple, kind: str, name: str, args: tuple = (), payload=None) -> Ty:
        existing = self._by_key.get(key)
        if existing is not None:
            return self._types[existing]
        ty = Ty(len(self._types), kind, name, args, payload)
        self._types.append(ty)
        self._by_key[key] = ty.id
        return ty

    def get(self, tyid: int) -> Ty:
        return self._types[tyid]

    def list_of(self, elem: Ty) -> Ty:
        return self._intern(("list", elem.id), "list", "List", (elem.id,))

    def array_of(self, elem: Ty, size: int | None) -> Ty:
        return self._intern(("array", elem.id, size), "array", "Array", (elem.id,), size)

    def map_of(self, key: Ty, value: Ty) -> Ty:
        return self._intern(("map", key.id, value.id), "map", "Map", (key.id, value.id))

    def set_of(self, elem: Ty) -> Ty:
        return self._intern(("set", elem.id), "set", "Set", (elem.id,))

    def tuple_of(self, elems: list[Ty]) -> Ty:
        return self._intern(("tuple",) + tuple(e.id for e in elems), "tuple", "Tuple", tuple(e.id for e in elems))

    def optional_of(self, inner: Ty) -> Ty:
        return self._intern(("optional", inner.id), "optional", "Optional", (inner.id,))

    def result_of(self, ok: Ty, err: Ty) -> Ty:
        return self._intern(("result", ok.id, err.id), "result", "Result", (ok.id, err.id))

    def fn_of(self, params: list[Ty], ret: Ty) -> Ty:
        return self._intern(
            ("fn",) + tuple(p.id for p in params) + (ret.id,),
            "function",
            "Function",
            tuple(p.id for p in params) + (ret.id,),
        )

    def nominal(self, name: str, args: list[Ty] | None = None) -> Ty:
        args = args or []
        return self._intern(("nominal", name) + tuple(a.id for a in args), "nominal", name, tuple(a.id for a in args))

    def interface(self, name: str) -> Ty:
        return self._intern(("interface", name), "interface", name)

    def alias(self, name: str) -> Ty:
        return self._intern(("alias", name), "alias", name)

    def type_var(self, name: str) -> Ty:
        self._next_var += 1
        return self._intern(("var", name), "var", name)

    def fresh_var(self, hint: str = "T") -> Ty:
        self._next_var += 1
        return self._intern(("var", f"${hint}{self._next_var}"), "var", f"?{hint}{self._next_var}")

    def self_type(self, target: Ty) -> Ty:
        return self._intern(("self", target.id), "self", "Self", (target.id,))

    # -- display ---------------------------------------------------------
    def display(self, tyid: int) -> str:
        return self._display(self.get(tyid))

    def _display(self, ty: Ty) -> str:
        kind = ty.kind
        if kind == "builtin":
            return ty.name
        if kind == "list":
            return f"[{self.display(ty.args[0])}]"
        if kind == "array":
            inner = self.display(ty.args[0])
            return f"[{inner}; {ty.payload}]" if ty.payload is not None else f"[{inner}; _]"
        if kind == "map":
            return f"{{{self.display(ty.args[0])}: {self.display(ty.args[1])}}}"
        if kind == "set":
            return f"{{{self.display(ty.args[0])}}}"
        if kind == "tuple":
            return "(" + ", ".join(self.display(a) for a in ty.args) + ")"
        if kind == "optional":
            return f"{self.display(ty.args[0])}?"
        if kind == "result":
            return f"Result<{self.display(ty.args[0])}, {self.display(ty.args[1])}>"
        if kind == "function":
            if not ty.args:
                return "function()"
            params = ", ".join(self.display(a) for a in ty.args[:-1])
            return f"function({params}) -> {self.display(ty.args[-1])}"
        if kind == "nominal":
            if ty.args:
                return ty.name + "<" + ", ".join(self.display(a) for a in ty.args) + ">"
            return ty.name
        if kind == "alias":
            return ty.name
        if kind == "self":
            return f"Self<{self.display(ty.args[0])}>" if ty.args else "Self"
        if kind == "var":
            return ty.name
        if kind == "interface":
            return f"interface {ty.name}"
        return ty.name or kind


# Convenience singleton used by tools that do not need interning.
_STORE = TypeStore()
UNIT = _STORE.unit
INT = _STORE.int
FLOAT = _STORE.float
BOOL = _STORE.bool
STRING = _STORE.string
CHAR = _STORE.char
ERROR = _STORE.error
NEVER = _STORE.never
