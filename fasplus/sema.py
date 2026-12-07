"""Semantic analysis for FAS+.

Phases:

1. **Declaration collection** – items are registered before any body is checked,
   so declaration order never matters and recursion works naturally.
2. **Body type checking** – expressions are inferred, generics are instantiated
   on demand, and the structural rules (mutability, moves) are enforced.
3. **Exhaustiveness checking** – every ``match`` must handle all cases.

The result is a :class:`TypedProgram` consumed by the bytecode compiler.
"""

from __future__ import annotations

import difflib
from dataclasses import dataclass, field

from . import ast
from .diagnostics import DiagnosticBag
from .source import NO_SPAN, Span
from .types import Ty, TypeStore

PRIMITIVE_NAMES = {
    "Int", "Int8", "Int16", "Int32", "Int64",
    "UInt8", "UInt16", "UInt32", "UInt64",
    "Float", "Float32", "Float64",
    "Bool", "String", "Char", "Unit", "Any",
}

INT_TYPES = {"Int", "Int8", "Int16", "Int32", "Int64", "UInt8", "UInt16", "UInt32", "UInt64"}
FLOAT_TYPES = {"Float", "Float32", "Float64"}


class SymbolKind:
    VARIABLE = "variable"
    PARAMETER = "parameter"
    FUNCTION = "function"
    STRUCT = "struct"
    ENUM = "enum"
    INTERFACE = "interface"
    MODULE = "module"
    CONSTANT = "constant"
    TYPE_ALIAS = "type alias"
    VARIANT = "variant"
    BUILTIN = "built-in function"
    METHOD = "method"


@dataclass
class Symbol:
    name: str
    kind: str
    ty: Ty | None = None
    span: Span = NO_SPAN
    is_public: bool = False
    decl: object = None
    module: int = -1
    doc: str | None = None
    is_async: bool = False
    is_extern: bool = False
    builtin: str | None = None
    variant_of: str | None = None
    generic: bool = False
    type_args: tuple = ()
    moved: bool = False
    used: bool = False
    is_copy: bool = True
    mutable: bool = False


class Scope:
    def __init__(self, parent: "Scope | None" = None) -> None:
        self.parent = parent
        self.symbols: dict[str, Symbol] = {}

    def define(self, sym: Symbol) -> Symbol | None:
        previous = self.symbols.get(sym.name)
        self.symbols[sym.name] = sym
        return previous

    def lookup(self, name: str) -> Symbol | None:
        scope: Scope | None = self
        while scope is not None:
            if name in scope.symbols:
                return scope.symbols[name]
            scope = scope.parent
        return None

    def lookup_local(self, name: str) -> Symbol | None:
        return self.symbols.get(name)

    def mark_used(self, name: str) -> None:
        scope: Scope | None = self
        while scope is not None:
            if name in scope.symbols:
                scope.symbols[name].used = True
                return
            scope = scope.parent


@dataclass
class ModuleInfo:
    name: str
    file_id: int
    path: tuple[str, ...]
    exports: dict[str, Symbol] = field(default_factory=dict)
    aliases: dict[str, str] = field(default_factory=dict)  # local name -> module name


@dataclass
class StructInfo:
    name: str
    decl: ast.StructDecl
    type_params: list[str]
    fields: list[tuple[str, Ty, bool]]
    field_index: dict[str, int]
    module: int


@dataclass
class EnumInfo:
    name: str
    decl: ast.EnumDecl | None
    type_params: list[str]
    variants: dict[str, list[Ty]]
    module: int


@dataclass
class FunctionInfo:
    name: str
    decl: ast.FunctionDecl
    type_params: list[str]
    param_tys: list[Ty]
    ret: Ty
    module: int
    owner: str | None = None
    has_defaults: int = 0
    variadic: bool = False
    mutates_self: bool = False
    qualified: str = ""

    def __post_init__(self) -> None:
        if not self.qualified:
            self.qualified = f"@{self.module}:{self.name}"


@dataclass
class TypedProgram:
    store: TypeStore
    modules: list[ModuleInfo]
    structs: dict[str, StructInfo]
    enums: dict[str, EnumInfo]
    functions: dict[str, FunctionInfo]
    methods: dict[str, dict[str, FunctionInfo]]
    interfaces: dict[str, ast.InterfaceDecl]
    constants: dict[str, Ty]
    expr_types: dict[int, int]
    entry: FunctionInfo | None
    globals: dict[str, Symbol]
    diagnostics: DiagnosticBag
    interface_impls: dict = field(default_factory=dict)


_BUILTIN_RETURNS = {
    "print": lambda ts: ts.unit,
    "print_error": lambda ts: ts.unit,
    "panic": lambda ts: ts.never,
    "read_line": lambda ts: ts.string,
    "input": lambda ts: ts.string,
    "assert": lambda ts: ts.unit,
    "int": lambda ts: ts.int,
    "float": lambda ts: ts.float,
    "string": lambda ts: ts.string,
    "bool": lambda ts: ts.bool,
    "char": lambda ts: ts.char,
    "byte": lambda ts: ts.uint8,
    "len": lambda ts: ts.int,
}


_MUTATING_METHODS = {
    "push", "push_all", "pop", "remove_at", "set", "remove", "clear", "extend",
    "add", "sort", "reverse_in_place",
}


def _as_call(expr: ast.MethodCall) -> ast.Call:
    """Reinterpret `module.function(...)` as a plain call."""
    return ast.Call(expr.span, expr.receiver, expr.args, expr.type_args)


def _as_path(expr: ast.Expr) -> list[str] | None:
    """Return the dotted path of a Field/Ident chain, or None."""
    parts: list[str] = []
    node = expr
    while isinstance(node, ast.GenericRef):
        node = node.target
    while isinstance(node, ast.Field):
        parts.append(node.name)
        node = node.receiver
    if isinstance(node, ast.Ident):
        parts.append(node.name)
        return list(reversed(parts))
    return None


class _Abort(Exception):
    """Internal: abandon the current construct after an error was reported."""


_METHOD_INTRINSICS = object()


class SemanticAnalyzer:
    def __init__(self) -> None:
        self.store = TypeStore()
        self.bag = DiagnosticBag()
        self.modules: list[ModuleInfo] = []
        self.structs: dict[str, StructInfo] = {}
        self.enums: dict[str, EnumInfo] = {}
        self.functions: dict[str, FunctionInfo] = {}
        self.methods: dict[str, dict[str, FunctionInfo]] = {}
        self.interfaces: dict[str, ast.InterfaceDecl] = {}
        # interface name -> {implementing type name -> {method name: FunctionInfo}}
        self.interface_impls: dict[str, dict[str, dict[str, FunctionInfo]]] = {}
        self._impl_queue: list[tuple[ast.ImplBlock, ModuleInfo, int]] = []
        self.type_aliases: dict[str, ast.TypeAlias] = {}
        self.constants: dict[str, Ty] = {}
        self.globals: dict[str, Symbol] = {}
        self.expr_types: dict[int, int] = {}
        self.current_module = 0
        self.extern_decls: dict[str, ast.ExternFunction] = {}
        self._signature_cache: dict[int, tuple[list[str], list[Ty], Ty]] = {}
        self.current_function: FunctionInfo | None = None
        self.scope_stack: list[Scope] = []
        self.return_ty: Ty = self.store.unit
        # Type parameters of the declaration whose body is being checked, so a
        # nested annotation such as `var result: [U] = []` resolves.
        self.type_params: dict[str, Ty] = {}
        self._install_builtin_types()
        self._install_builtin_functions()
        self._install_builtin_variants()

    # ==================================================================
    # Builtin installation
    # ==================================================================
    def _install_builtin_types(self) -> None:
        ts = self.store
        self.enums["Option"] = EnumInfo(
            "Option", None, ["T"], {"Some": [ts.type_var("T")], "None": []}, -1
        )
        self.enums["Result"] = EnumInfo(
            "Result", None, ["T", "E"], {"Ok": [ts.type_var("T")], "Err": [ts.type_var("E")]}, -1
        )
        self.enums["Ordering"] = EnumInfo(
            "Ordering", None, [], {"Less": [], "Equal": [], "Greater": []}, -1
        )

    def _install_builtin_functions(self) -> None:
        ts = self.store
        any_ = ts.any

        def fn(name: str, params: list[Ty], ret: Ty, doc: str = "", generic: bool = False) -> None:
            ty = ts.fn_of(params, ret) if params or ret is not ts.unit else ts.fn_of([], ts.unit)
            self.globals[name] = Symbol(
                name, SymbolKind.BUILTIN, ty, NO_SPAN, doc=doc, builtin=name, generic=generic
            )

        fn("print", [], ts.unit, "Writes values to standard output, separated by spaces.")
        fn("print_error", [], ts.unit, "Writes values to standard error.")
        fn("read_line", [], ts.string, "Reads one line from standard input without the newline.")
        fn("input", [ts.string], ts.string, "Writes a prompt, then reads one line.")
        fn("assert", [ts.bool], ts.unit, "Stops the program if the condition is false.")
        fn("panic", [], ts.never, "Stops the program with an error message.")
        fn("int", [any_], ts.int, "Converts a value to Int.")
        fn("float", [any_], ts.float, "Converts a value to Float.")
        fn("string", [any_], ts.string, "Converts a value to String.")
        fn("bool", [any_], ts.bool, "Converts a value to Bool.")
        fn("char", [ts.int], ts.char, "Converts a Unicode code point to a Char.")
        fn("byte", [ts.int], ts.uint8, "Converts an Int to UInt8 (0..255).")
        fn("len", [any_], ts.int, "Returns the number of elements in a list, map, set or string.")
        # marker: variadic builtins
        for name in ("print", "print_error", "panic"):
            self.globals[name].decl = ("variadic",)

    def _install_builtin_variants(self) -> None:
        ts = self.store
        for enum_name, variants in (("Option", ("Some", "None")), ("Result", ("Ok", "Err")), ("Ordering", ("Less", "Equal", "Greater"))):
            for variant in variants:
                self.globals.setdefault(
                    variant,
                    Symbol(variant, SymbolKind.VARIANT, None, NO_SPAN, variant_of=enum_name,
                           doc=f"Constructor of `{enum_name}.{variant}`."),
                )

    # ==================================================================
    # Public entry point
    # ==================================================================
    def analyze(self, modules: list[tuple[str, ast.Module, int]]) -> TypedProgram:
        for index, (name, module_ast, file_id) in enumerate(modules):
            self.modules.append(ModuleInfo(name, file_id, tuple(name.split("."))))
        for index, (name, module_ast, file_id) in enumerate(modules):
            self.current_module = index
            self._collect_module_header(module_ast, index)
        for index, (name, module_ast, file_id) in enumerate(modules):
            self.current_module = index
            self._collect(module_ast, index)
        self._collect_interface_impls()
        for index, (name, module_ast, file_id) in enumerate(modules):
            self.current_module = index
            for item in module_ast.items:
                self._check_item(item, index)
        entry = self.functions.get("@0:main") or self.functions.get("main")
        has_tests = any(
            info.name.startswith("test_") for info in self.functions.values() if info.owner is None
        )
        if entry is None and not has_tests:
            self.bag.error(
                "E0210",
                "this program has no `main` function",
                help="A runnable program needs `function main() { ... }`.",
            )
        elif entry is not None and entry.param_tys:
            self.bag.error(
                "E0211",
                "`main` cannot take parameters",
                entry.decl.name_span,
                help="Read command-line arguments with `std.process.arguments()` instead.",
            )
        return TypedProgram(
            store=self.store,
            modules=self.modules,
            structs=self.structs,
            enums=self.enums,
            functions=self.functions,
            methods=self.methods,
            interfaces=self.interfaces,
            constants=self.constants,
            expr_types=self.expr_types,
            entry=entry,
            globals=self.globals,
            diagnostics=self.bag,
            interface_impls=self.interface_impls,
        )

    # ==================================================================
    # Declaration collection
    # ==================================================================
    def _collect_module_header(self, module: ast.Module, module_index: int) -> None:
        """Register module names and import aliases before any item is analysed."""
        info = self.modules[module_index]
        by_name = {m.name: m for m in self.modules}
        for item in module.items:
            if not isinstance(item, ast.ImportDecl):
                continue
            name = ".".join(item.path)
            target = by_name.get(name)
            if target is None:
                self.bag.error(
                    "E0212",
                    f"cannot find module `{name}`",
                    item.span,
                    help="Check the module path. Standard modules include std.core, std.math, std.string, std.time, std.fs, std.json.",
                )
                continue
            local = item.alias or item.path[-1]
            info.aliases[local] = name
            symbol = Symbol(local, SymbolKind.MODULE, None, item.span, module=module_index, decl=target)
            previous = self.globals.get(local)
            # The real module alias wins over a same-named wrapper function, so
            # `import std.string` exposes members even though `string(value)`
            # exists as a builtin conversion.
            if previous is None or previous.kind is not SymbolKind.MODULE:
                self.globals[local] = symbol

    def _collect(self, module: ast.Module, module_index: int) -> None:
        info = self.modules[module_index]
        # Types first: a function may use a structure or an enumeration that is
        # declared further down the file, so all type names must exist before
        # any signature is resolved.
        type_items = (ast.ImportDecl, ast.StructDecl, ast.EnumDecl, ast.InterfaceDecl, ast.TypeAlias)
        for phase in (type_items, None):
            for item in module.items:
                if phase is not None and not isinstance(item, phase):
                    continue
                if phase is None and isinstance(item, type_items):
                    continue
                try:
                    self._collect_item(item, info, module_index)
                except _Abort:
                    continue

    def _collect_item(self, item: ast.Item, info: ModuleInfo, module_index: int) -> None:
        if isinstance(item, ast.ImportDecl):
            name = ".".join(item.path)
            target = self._module_by_name(name)
            if target is None:
                return
            if item.names:
                for wanted in item.names:
                    exported = target.exports.get(wanted)
                    if exported is None:
                        self.bag.error(
                            "E0213",
                            f"module `{name}` does not export `{wanted}`",
                            item.span,
                            help=f"Check the exports of `{name}`.",
                        )
                        continue
                    info.exports.setdefault(wanted, exported)
                    self.globals.setdefault(wanted, exported)
            else:
                for exported_name, sym in target.exports.items():
                    if not sym.is_public:
                        continue
                    info.exports.setdefault(exported_name, sym)
                    self.globals.setdefault(exported_name, sym)
            return
        if isinstance(item, ast.StructDecl):
            self._collect_struct(item, info, module_index)
        elif isinstance(item, ast.EnumDecl):
            self._collect_enum(item, info, module_index)
        elif isinstance(item, ast.InterfaceDecl):
            self.interfaces[item.name] = item
            info.exports[item.name] = Symbol(
                item.name, SymbolKind.INTERFACE, self.store.interface(item.name), item.name_span,
                item.is_public, item, module_index, item.doc,
            )
            self.globals.setdefault(item.name, info.exports[item.name])
        elif isinstance(item, ast.FunctionDecl):
            self._collect_function(item, info, module_index, owner=None)
        elif isinstance(item, ast.ImplBlock):
            self._collect_impl(item, info, module_index)
        elif isinstance(item, ast.ConstDecl):
            ty = self._resolve_type(item.type_ann, {}) if item.type_ann else self.store.any
            self.constants[item.name] = ty
            sym = Symbol(item.name, SymbolKind.CONSTANT, ty, item.name_span, item.is_public, item, module_index)
            sym.decl = item
            info.exports[item.name] = sym
            self.globals.setdefault(item.name, sym)
        elif isinstance(item, ast.TypeAlias):
            self.type_aliases[item.name] = item
            info.exports[item.name] = Symbol(
                item.name, SymbolKind.TYPE_ALIAS, None, item.span, item.is_public, item, module_index
            )
        elif isinstance(item, ast.ExternFunction):
            param_tys = [self._resolve_type(p.type_ann, {}) if p.type_ann else self.store.any for p in item.params]
            ret = self._resolve_type(item.ret, {}) if item.ret else self.store.unit
            info_obj = FunctionInfo(item.name, None, [], param_tys, ret, module_index)  # type: ignore[arg-type]
            self.functions[item.name] = info_obj
            self.extern_decls[item.name] = item
            sym = Symbol(
                item.name,
                SymbolKind.FUNCTION,
                self.store.fn_of(param_tys, ret),
                item.span,
                is_public=True,
                decl=item,
                module=module_index,
                is_extern=True,
                builtin=item.extern_name,
            )
            self.globals.setdefault(item.name, sym)
            info.exports[item.name] = sym
            self.globals.setdefault(item.name, sym)

    def _collect_struct(self, decl: ast.StructDecl, info: ModuleInfo, module_index: int) -> None:
        env = {name: self.store.type_var(name) for name in (tp.name for tp in decl.type_params)}
        fields: list[tuple[str, Ty, bool]] = []
        field_index: dict[str, int] = {}
        for field_decl in decl.fields:
            if field_decl.name in field_index:
                self.bag.error(
                    "E0201",
                    f"structure `{decl.name}` declares the field `{field_decl.name}` twice",
                    field_decl.name_span,
                    help="Remove the duplicate field.",
                )
                continue
            field_index[field_decl.name] = len(fields)
            fields.append((field_decl.name, self._resolve_type(field_decl.type_ann, env), field_decl.is_public))
        self.structs[decl.name] = StructInfo(
            decl.name, decl, [tp.name for tp in decl.type_params], fields, field_index, module_index
        )
        # Types are also reachable under their module-qualified name so
        # `collections.Stack<Int> { ... }` resolves after `import std.collections`.
        self.structs[f"{info.name}.{decl.name}"] = self.structs[decl.name]
        nominal = self.store.nominal(decl.name, [env[p] for p in self.structs[decl.name].type_params])
        sym = Symbol(decl.name, SymbolKind.STRUCT, nominal, decl.name_span, decl.is_public, decl, module_index, decl.doc)
        info.exports[decl.name] = sym
        self.globals.setdefault(decl.name, sym)

    def _collect_enum(self, decl: ast.EnumDecl, info: ModuleInfo, module_index: int) -> None:
        env = {name: self.store.type_var(name) for name in (tp.name for tp in decl.type_params)}
        variants: dict[str, list[Ty]] = {}
        for variant in decl.variants:
            if variant.name in variants:
                self.bag.error(
                    "E0202",
                    f"enumeration `{decl.name}` declares the variant `{variant.name}` twice",
                    variant.name_span,
                )
                continue
            variants[variant.name] = [self._resolve_type(t, env) for t in variant.payload]
        self.enums[decl.name] = EnumInfo(decl.name, decl, [tp.name for tp in decl.type_params], variants, module_index)
        nominal = self.store.nominal(decl.name, [env[p] for p in self.enums[decl.name].type_params])
        sym = Symbol(decl.name, SymbolKind.ENUM, nominal, decl.name_span, decl.is_public, decl, module_index, decl.doc)
        info.exports[decl.name] = sym
        self.globals.setdefault(decl.name, sym)

    def _collect_function(
        self,
        decl: ast.FunctionDecl,
        info: ModuleInfo,
        module_index: int,
        owner: str | None,
        owner_type_params: list[str] | None = None,
    ) -> None:
        type_params, param_tys, ret = self._signature(decl, owner_type_params)
        if owner_type_params:
            # Methods of a generic type see the type's parameters (already
            # resolved during collection) in addition to their own.
            type_params = list(owner_type_params) + [t for t in type_params if t not in owner_type_params]
            if owner is not None:
                resolved = self._signature_cache[id(decl)]
                self._signature_cache[id(decl)] = (type_params, resolved[1], resolved[2])
        has_defaults = sum(1 for p in decl.params if p.default is not None)
        variadic = bool(decl.params) and decl.params[-1].variadic
        key = f"{owner}.{decl.name}" if owner else f"@{module_index}:{decl.name}"
        if owner is None and key in self.functions and self.functions[key].module == module_index:
            self.bag.error(
                "E0203",
                f"function `{decl.name}` is declared more than once",
                decl.name_span,
                label="duplicate declaration",
                help="Rename one of them or remove the duplicate.",
            )
            raise _Abort()
        func_info = FunctionInfo(
            decl.name, decl, type_params, param_tys, ret, module_index, owner, has_defaults, variadic
        )
        func_info.qualified = key
        if owner is None:
            self.functions[key] = func_info
            fn_ty = self.store.fn_of(param_tys, ret)
            sym = Symbol(
                decl.name, SymbolKind.FUNCTION, fn_ty, decl.name_span, decl.is_public, decl,
                module_index, decl.doc, is_async=decl.is_async, generic=bool(type_params),
            )
            info.exports[decl.name] = sym
            self.globals.setdefault(decl.name, sym)
        else:
            self.methods.setdefault(owner, {})[decl.name] = func_info
        return func_info

    def _collect_impl(self, block: ast.ImplBlock, info: ModuleInfo, module_index: int) -> None:
        target = ".".join(block.target)
        if block.interface is not None:
            # `impl Interface for Type` is validated after every declaration is
            # collected, so interfaces and types may be written in any order.
            self._impl_queue.append((block, info, module_index))
            return
        if target not in self.structs and target not in self.enums:
            self.bag.error(
                "E0204",
                f"cannot add methods to `{target}` because it is not a structure or enumeration declared in this module",
                block.span,
                help="Methods belong next to the type: declare the type in the same module.",
            )
            return
        target_params = [tp.name for tp in block.type_params]
        if not target_params:
            declared = self.structs.get(target) or self.enums.get(target)
            target_params = list(declared.type_params) if declared is not None else []
        for method in block.methods:
            self._signature(method, target_params)  # validate types early
            self._collect_function(method, info, module_index, owner=target, owner_type_params=target_params)

    def _collect_interface_impls(self) -> None:
        for block, info, module_index in self._impl_queue:
            assert block.interface is not None
            interface_name = block.interface.path[-1]
            target = ".".join(block.target)
            interface = self.interfaces.get(interface_name)
            if interface is None:
                self.bag.error(
                    "E0260",
                    f"cannot find interface `{interface_name}`",
                    block.interface.span,
                    help="Declare the interface before implementing it.",
                )
                continue
            if target not in self.structs and target not in self.enums:
                self.bag.error(
                    "E0204",
                    f"cannot implement `{interface_name}` for `{target}`: it is not a structure or enumeration",
                    block.span,
                    help="Interfaces are implemented by structures and enumerations.",
                )
                continue
            required = {m.name: m for m in interface.methods}
            provided: dict[str, FunctionInfo] = {}
            for method in block.methods:
                if method.name in required:
                    self._signature(method)
                    provided[method.name] = self._collect_function(
                        method, info, module_index, owner=target
                    )
                else:
                    self.bag.error(
                        "E0261",
                        f"`{method.name}` is not a method of interface `{interface_name}`",
                        method.name_span,
                        help=f"Interface `{interface_name}` declares: {', '.join(required) or 'no methods'}.",
                    )
            missing = [name for name in required if name not in provided]
            if missing:
                self.bag.error(
                    "E0262",
                    f"`{target}` does not implement {', '.join('`' + m + '`' for m in missing)} of interface `{interface_name}`",
                    block.span,
                    help="Add the missing method(s) to this `impl` block.",
                )
            self.interface_impls.setdefault(interface_name, {})[target] = provided

    def _signature(
        self, decl: ast.FunctionDecl, outer_params: list[str] | None = None
    ) -> tuple[list[str], list[Ty], Ty]:
        cached = self._signature_cache.get(id(decl))
        if cached is not None:
            return cached
        type_params = [tp.name for tp in decl.type_params]
        env = {name: self.store.type_var(name) for name in (outer_params or [])}
        for name in type_params:
            env.setdefault(name, self.store.type_var(name))
        param_tys: list[Ty] = []
        for param in decl.params:
            if param.type_ann is not None:
                param_tys.append(self._resolve_type(param.type_ann, env))
            elif param.default is not None:
                param_tys.append(self.store.any)
            else:
                self.bag.error(
                    "E0214",
                    f"parameter `{param.name}` needs a type annotation",
                    param.name_span,
                    help="Write `name: Type`, for example `count: Int`.",
                )
                param_tys.append(self.store.error)
        ret = self._resolve_type(decl.ret, env) if decl.ret is not None else self.store.unit
        result = (type_params, param_tys, ret)
        self._signature_cache[id(decl)] = result
        return result

    # ==================================================================
    # Type expression resolution
    # ==================================================================
    def _resolve_type(self, expr: ast.TypeExpr | None, env: dict[str, Ty]) -> Ty:
        ts = self.store
        if expr is None:
            return ts.unit
        if isinstance(expr, ast.NamedType):
            name = expr.path[-1]
            if len(expr.path) > 1:
                module_name = ".".join(expr.path[:-1])
                symbol = self.globals.get(module_name)
                if (
                    symbol is not None
                    and symbol.kind is SymbolKind.MODULE
                    and isinstance(symbol.decl, ModuleInfo)
                ):
                    # `import std.collections` makes `collections.Stack` valid.
                    module_name = symbol.decl.name
                sym = self._module_export(module_name, name)
                if sym is None:
                    self.bag.error(
                        "E0205",
                        f"cannot find type `{'.'.join(expr.path)}`",
                        expr.span,
                        help="Check that the module is imported and exports this type.",
                    )
                    return ts.error
                return self._symbol_type(sym, expr.args, env, expr.span)
            if name in env:
                return env[name]
            if name in self.type_params:
                return self.type_params[name]
            if name in PRIMITIVE_NAMES:
                return ts.make_builtin(name)
            if name in self.type_aliases:
                alias = self.type_aliases[name]
                inner = dict(env)
                for tp in alias.type_params:
                    inner[tp.name] = ts.fresh_var(tp.name)
                return self._resolve_type(alias.target, inner)
            if name == "Task":
                # `Task<T>` is the handle returned by `spawn` and `async function`.
                args = [self._resolve_type(a, env) for a in expr.args]
                return ts.nominal("Task", args or [ts.fresh_var("T")])
            if name in ("List", "Map", "Set", "Array"):
                # `List<T>` and friends are spelled out where a reader prefers the
                # name to the bracket syntax; both resolve to the same type.
                args = [self._resolve_type(a, env) for a in expr.args]
                if name == "List" and len(args) == 1:
                    return ts.list_of(args[0])
                if name == "Set" and len(args) == 1:
                    return ts.set_of(args[0])
                if name == "Map" and len(args) == 2:
                    return ts.map_of(args[0], args[1])
                self.bag.error(
                    "E0216",
                    f"`{name}` needs {2 if name == 'Map' else 1} type argument(s)",
                    expr.span,
                )
                return ts.error
            if name in ("Option", "Result"):
                args = [self._resolve_type(a, env) for a in expr.args]
                if name == "Option":
                    return ts.optional_of(args[0] if args else ts.fresh_var("T"))
                return ts.result_of(
                    args[0] if args else ts.fresh_var("T"),
                    args[1] if len(args) > 1 else ts.fresh_var("E"),
                )
            if name in self.structs or name in self.enums:
                info = self.structs.get(name) or self.enums.get(name)
                params = info.type_params  # type: ignore[union-attr]
                if expr.args:
                    args = [self._resolve_type(a, env) for a in expr.args]
                    if len(args) != len(params):
                        self.bag.error(
                            "E0215",
                            f"`{name}` expects {len(params)} type argument(s) but {len(args)} were given",
                            expr.span,
                        )
                    return ts.nominal(name, args)
                return ts.nominal(name, [ts.fresh_var(p) for p in params])
            if name in self.interfaces:
                return ts.interface(name)
            if name in self.globals:
                sym = self.globals[name]
                if sym.kind in (SymbolKind.STRUCT, SymbolKind.ENUM):
                    return self._symbol_type(sym, expr.args, env, expr.span)
            hint = difflib.get_close_matches(name, list(self.structs) + list(self.enums) + list(PRIMITIVE_NAMES), n=1)
            self.bag.error(
                "E0206",
                f"unknown type `{name}`",
                expr.span,
                help=f"Did you mean `{hint[0]}`?" if hint else "Declare the type before using it.",
            )
            return ts.error
        if isinstance(expr, ast.OptionalType):
            return ts.optional_of(self._resolve_type(expr.inner, env))
        if isinstance(expr, ast.ListType):
            return ts.list_of(self._resolve_type(expr.elem, env))
        if isinstance(expr, ast.ArrayType):
            elem = self._resolve_type(expr.elem, env)
            # `[T]` is a growable list; `[T; N]` is a fixed-size array.
            return ts.list_of(elem) if expr.size is None else ts.array_of(elem, expr.size)
        if isinstance(expr, ast.MapType):
            return ts.map_of(self._resolve_type(expr.key, env), self._resolve_type(expr.value, env))
        if isinstance(expr, ast.SetType):
            return ts.set_of(self._resolve_type(expr.elem, env))
        if isinstance(expr, ast.TupleType):
            return ts.tuple_of([self._resolve_type(e, env) for e in expr.elems])
        if isinstance(expr, ast.FuncType):
            return ts.fn_of(
                [self._resolve_type(p, env) for p in expr.params],
                self._resolve_type(expr.ret, env) if expr.ret else ts.unit,
            )
        if isinstance(expr, ast.SelfType):
            return env.get("Self", ts.error)
        self.bag.error("E0207", "unsupported type syntax", expr.span)
        return ts.error

    def _function_in(self, name: str, module_index: int) -> FunctionInfo | None:
        """Look up a top-level function by name in the module that owns the call site."""
        info = self.functions.get(f"@{module_index}:{name}")
        if info is not None:
            return info
        return self.functions.get(name)

    def _module_by_name(self, name: str) -> ModuleInfo | None:
        for module in self.modules:
            if module.name == name:
                return module
        return None

    def _module_export(self, module_name: str, name: str) -> Symbol | None:
        for module in self.modules:
            if module.name == module_name:
                return module.exports.get(name)
        return None

    def _symbol_type(self, sym: Symbol, args: list[ast.TypeExpr], env: dict[str, Ty], span: Span) -> Ty:
        ts = self.store
        name = sym.name
        if name in self.structs or name in self.enums:
            info = self.structs.get(name) or self.enums.get(name)
            params = info.type_params  # type: ignore[union-attr]
            if args:
                resolved = [self._resolve_type(a, env) for a in args]
                if len(resolved) != len(params):
                    self.bag.error(
                        "E0215",
                        f"`{name}` expects {len(params)} type argument(s) but {len(resolved)} were given",
                        span,
                    )
                return ts.nominal(name, resolved)
            return ts.nominal(name, [ts.fresh_var(p) for p in params])
        if sym.ty is not None:
            return sym.ty
        return ts.error

    # ==================================================================
    # Body checking
    # ==================================================================
    def _check_item(self, item: ast.Item, module_index: int) -> None:
        if isinstance(item, ast.FunctionDecl):
            info = self.functions.get(f"@{module_index}:{item.name}")
            if info is not None:
                self._check_function(info)
        elif isinstance(item, ast.ImplBlock):
            target = ".".join(item.target)
            for method in item.methods:
                info = self.methods.get(target, {}).get(method.name)
                if info is not None:
                    self._check_function(info)

    def _check_function(self, info: FunctionInfo) -> None:
        decl = info.decl
        if decl is None or decl.body is None:
            return
        self.current_function = info
        self.return_ty = info.ret
        scope = Scope()
        self.scope_stack.append(scope)
        env = {name: self.store.type_var(name) for name in info.type_params}
        outer = self.current_module
        self.current_module = info.module
        previous_type_params = self.type_params
        self.type_params = env
        # Marker so the restore below is always paired with the assignment.
        try:
            if info.owner is not None:
                owner_info = self.structs.get(info.owner) or self.enums.get(info.owner)
                params = owner_info.type_params if owner_info else []
                self_ty = self.store.nominal(info.owner, [env.get(p, self.store.type_var(p)) for p in params])
                scope.define(Symbol("self", SymbolKind.PARAMETER, self_ty, decl.name_span, mutable=True))
            for index, param in enumerate(decl.params):
                ty = (
                    info.param_tys[index]
                    if index < len(info.param_tys)
                    else (self._resolve_type(param.type_ann, env) if param.type_ann else self.store.any)
                )
                if index < len(info.param_tys) and param.type_ann is None and param.default is not None:
                    init_ty = self.check_expr(param.default, scope)
                    ty = init_ty
                sym = Symbol(param.name, SymbolKind.PARAMETER, ty, param.name_span, mutable=True)
                sym.is_copy = self._is_copy(ty)
                previous = scope.define(sym)
                if previous is not None:
                    self.bag.error(
                        "E0216", f"parameter `{param.name}` is declared twice", param.name_span
                    )
                if param.default is not None and param.type_ann is not None:
                    ty_given = self.check_expr(param.default, scope)
                    self._expect(ty_given, ty, param.default.span, "default value")
            body_ty = self._check_block(decl.body, scope, new_scope=False)
            if info.ret.is_error:
                pass
            elif body_ty.is_never:
                pass
            elif not self._compatible(info.ret, body_ty):
                self.bag.error(
                    "E0217",
                    f"function `{decl.name}` should return {self.store.display(info.ret.id)} but its body produces {self.store.display(body_ty.id)}",
                    decl.body.span,
                    help=self._return_help(info.ret, body_ty),
                )
            info.mutates_self = self._body_mutates_self(decl.body)
        finally:
            self.scope_stack.pop()
            self.current_module = outer
            self.current_function = None
            self.type_params = previous_type_params

    def _return_help(self, expected: Ty, found: Ty) -> str:
        if not expected.is_error and expected.id == self.store.unit.id:
            return "Add `return value` only if the function declares a return type; otherwise the body must not end with a value."
        if not found.is_error and found.id == self.store.unit.id:
            return f"The body must end with a value of type {self.store.display(expected.id)} or use `return`."
        return "Make both types agree, or convert explicitly with `Int`, `Float` or `string`."

    def _body_mutates_self(self, body: ast.Block) -> bool:
        for stmt in _iter_all_statements(body):
            if isinstance(stmt, ast.AssignStmt):
                target: ast.Expr = stmt.target
                while isinstance(target, (ast.Field, ast.Index)):
                    if isinstance(target, ast.SelfExpr):
                        return True
                    target = target.receiver
        return False

    # -- statements -----------------------------------------------------
    def _check_block(self, block: ast.Block, scope: Scope, new_scope: bool = True) -> Ty:
        inner = Scope(scope) if new_scope else scope
        self.scope_stack.append(inner)
        try:
            diverges = False
            for idx, stmt in enumerate(block.statements):
                self._check_statement(stmt, inner)
                if isinstance(stmt, (ast.ReturnStmt, ast.BreakStmt, ast.ContinueStmt)):
                    diverges = True
                    if idx < len(block.statements) - 1:
                        self.bag.warning(
                            "W0402",
                            "this statement can never run because the code above it always leaves the block",
                            block.statements[idx + 1].span,
                            help="Remove the unreachable code, or change the preceding control flow.",
                        )
            if block.tail is not None:
                return self.check_expr(block.tail, inner)
            if diverges:
                return self.store.never
            return self.store.unit
        finally:
            self.scope_stack.pop()

    def _check_statement(self, stmt: ast.Stmt, scope: Scope) -> None:
        ts = self.store
        if isinstance(stmt, ast.LetStmt):
            declared: Ty | None = None
            init_ty: Ty | None = None
            if stmt.init is not None:
                declared = self._resolve_type(stmt.type_ann, {}) if stmt.type_ann else None
                init_ty = self.check_expr(stmt.init, scope, expected=declared)
            elif stmt.type_ann is not None:
                declared = self._resolve_type(stmt.type_ann, {})
            if declared is not None and init_ty is not None:
                self._expect(init_ty, declared, stmt.init.span, "initial value")
                ty = declared
            elif init_ty is not None:
                ty = init_ty
            elif declared is not None:
                ty = declared
            else:
                ty = ts.error
            self._bind_pattern(stmt.pattern, ty, scope, mutable=stmt.mutable, kind=SymbolKind.VARIABLE)
            if stmt.init is not None and isinstance(stmt.pattern, ast.BindingPattern):
                source = self._moved_source(stmt.init)
                if source is not None and not self._is_copy(ty):
                    source.moved = True
            return
        if isinstance(stmt, ast.ExprStmt):
            self.check_expr(stmt.expr, scope)
            return
        if isinstance(stmt, ast.AssignStmt):
            target_ty = self.check_expr(stmt.target, scope)
            value_ty = self.check_expr(stmt.value, scope, expected=target_ty)
            if stmt.op == "=":
                self._expect(value_ty, target_ty, stmt.value.span, "assignment")
            else:
                binary_op = stmt.op.rstrip("=")
                result = self._binary_result(binary_op, target_ty, value_ty, stmt.span)
                self._expect(result, target_ty, stmt.span, "compound assignment")
            self._check_assignable(stmt.target, scope)
            return
        if isinstance(stmt, ast.WhileStmt):
            cond_ty = self.check_expr(stmt.cond, scope)
            self._expect(cond_ty, ts.bool, stmt.cond.span, "while condition", cond_msg="conditions must be Bool")
            self._check_block(stmt.body, scope)
            return
        if isinstance(stmt, ast.ForStmt):
            iter_ty = self.check_expr(stmt.iterable, scope)
            elem = self._iter_element(iter_ty, stmt.iterable.span)
            loop_scope = Scope(scope)
            self._bind_pattern(stmt.pattern, elem, loop_scope, mutable=False, kind=SymbolKind.VARIABLE)
            self._check_block(stmt.body, loop_scope)
            return
        if isinstance(stmt, ast.LoopStmt):
            self._check_block(stmt.body, scope)
            return
        if isinstance(stmt, ast.ReturnStmt):
            if self.current_function is None:
                self.bag.error("E0218", "`return` outside a function", stmt.span)
                return
            declared = self.return_ty
            if stmt.value is None:
                if not self._compatible(declared, ts.unit):
                    self.bag.error(
                        "E0219",
                        f"this function must return {ts.display(declared.id)}",
                        stmt.span,
                        help="Return a value, or declare the function without a return type.",
                    )
            else:
                value_ty = self.check_expr(stmt.value, scope, expected=declared)
                if not self._compatible(declared, value_ty):
                    self.bag.error(
                        "E0220",
                        f"returning {ts.display(value_ty.id)} from a function declared to return {ts.display(declared.id)}",
                        stmt.value.span,
                        help="Make the types match, or convert explicitly.",
                    )
            return
        if isinstance(stmt, (ast.BreakStmt, ast.ContinueStmt)):
            return
        self.bag.error("E0221", "unsupported statement", stmt.span)

    def _moved_source(self, expr: ast.Expr) -> Symbol | None:
        if isinstance(expr, ast.Ident):
            sym = self._lookup(expr.name)
            if sym is not None and sym.kind in (SymbolKind.VARIABLE, SymbolKind.PARAMETER):
                return sym
        return None

    def _bind_pattern(self, pattern: ast.Pattern, ty: Ty, scope: Scope, mutable: bool, kind: str) -> None:
        if isinstance(pattern, ast.BindingPattern):
            if pattern.name == "_":
                return
            sym = Symbol(pattern.name, kind, ty, pattern.span, mutable=mutable)
            sym.is_copy = self._is_copy(ty)
            previous = scope.define(sym)
            if previous is not None:
                self.bag.error(
                    "E0222",
                    f"`{pattern.name}` is already declared in this scope",
                    pattern.span,
                    help="Use a new name, or assign to the existing variable instead of re-declaring it.",
                )
            return
        if isinstance(pattern, ast.WildcardPattern):
            return
        if isinstance(pattern, ast.TuplePattern):
            if ty.kind == "tuple" and len(ty.args) == len(pattern.elems):
                for elem, sub in zip(pattern.elems, ty.args):
                    self._bind_pattern(elem, self.store.get(sub), scope, mutable, kind)
            elif not ty.is_error:
                self.bag.error(
                    "E0223",
                    f"cannot destructure {self.store.display(ty.id)} with {len(pattern.elems)} name(s)",
                    pattern.span,
                )
            return
        if isinstance(pattern, ast.StructPattern):
            struct = self.structs.get(".".join(pattern.path))
            if struct is None:
                self.bag.error("E0224", f"unknown structure `{'.'.join(pattern.path)}`", pattern.span)
                return
            for fname, sub in pattern.fields:
                field_ty = next((t for n, t, _ in struct.fields if n == fname), None)
                if field_ty is None:
                    self.bag.error(
                        "E0225", f"structure `{struct.name}` has no field `{fname}`", pattern.span
                    )
                    continue
                self._bind_pattern(sub, field_ty, scope, mutable, kind)
            return
        if isinstance(pattern, ast.ListPattern):
            elem_ty = ty.args[0] if ty.kind in ("list", "array") else self.store.any
            elem = self.store.get(elem_ty) if isinstance(elem_ty, int) else self.store.any
            for sub in pattern.elems:
                self._bind_pattern(sub, elem, scope, mutable, kind)
            return
        if isinstance(pattern, ast.LiteralPattern):
            return
        if isinstance(pattern, ast.RangePattern):
            return
        if isinstance(pattern, ast.OrPattern):
            # All alternatives must bind the same names with the same types.
            first_names: dict[str, Ty] | None = None
            for alternative in pattern.alternatives:
                self._bind_pattern(alternative, ty, Scope(scope), mutable, kind)
            return
        if isinstance(pattern, ast.VariantPattern):
            return

    def _check_assignable(self, target: ast.Expr, scope: Scope) -> None:
        if isinstance(target, ast.Ident):
            sym = self._lookup(target.name)
            if sym is None:
                return
            if not sym.mutable:
                if sym.kind is SymbolKind.CONSTANT:
                    self.bag.error(
                        "E0226",
                        f"cannot assign to the constant `{target.name}`",
                        target.span,
                        help="Constants are fixed at compile time.",
                    )
                else:
                    self.bag.error(
                        "E0227",
                        f"cannot assign to `{target.name}` because it is immutable",
                        target.span,
                        label="declared with `let`",
                        help=f"Declare it with `var {target.name} = ...` if it needs to change.",
                    )
            return
        if isinstance(target, ast.Field):
            base = target
            root: ast.Expr = target.receiver
            while isinstance(root, ast.Field):
                root = root.receiver
            if isinstance(root, ast.Ident):
                sym = self._lookup(root.name)
                if sym is not None and not sym.mutable:
                    self.bag.error(
                        "E0228",
                        f"cannot modify a field of `{root.name}` because the variable is immutable",
                        target.span,
                        help=f"Declare it with `var {root.name} = ...` to allow changes.",
                    )
            elif isinstance(root, ast.SelfExpr):
                pass
            return
        if isinstance(target, ast.Index):
            root = target.receiver
            if isinstance(root, ast.Ident):
                sym = self._lookup(root.name)
                if sym is not None and not sym.mutable:
                    self.bag.error(
                        "E0229",
                        f"cannot modify `{root.name}` because the variable is immutable",
                        target.span,
                        help=f"Declare it with `var {root.name} = ...` to allow changes.",
                    )
            return
        self.bag.error(
            "E0230",
            "this expression cannot be assigned to",
            target.span,
            help="Assignments target a variable, a field such as `player.health`, or an element such as `items[0]`.",
        )

    # ==================================================================
    # Expressions
    # ==================================================================
    def _record(self, expr: ast.Expr, ty: Ty) -> Ty:
        self.expr_types[id(expr)] = ty.id
        return ty

    def check_expr(self, expr: ast.Expr, scope: Scope, expected: Ty | None = None) -> Ty:
        ts = self.store
        if expected is not None:
            expected = self._resolve_var(expected)
        try:
            ty = self._check_expr(expr, scope, expected)
        except _Abort:
            ty = ts.error
        if expected is not None and not expected.is_error and not ty.is_error:
            if not self._compatible(expected, ty):
                if isinstance(expr, (ast.IntLit,)) and expected.is_float:
                    ty = expected
                else:
                    self.bag.error(
                        "E0231",
                        f"expected {ts.display(expected.id)} but found {ts.display(ty.id)}",
                        expr.span,
                        help=self._mismatch_help(expected, ty),
                    )
                    ty = expected
        self.expr_types[id(expr)] = ty.id
        return ty

    def _mismatch_help(self, expected: Ty, found: Ty) -> str:
        ts = self.store
        if expected.is_numeric and found.is_numeric:
            return (
                f"Use an explicit conversion such as `Int(..)` or `Float(..)`; "
                f"FAS+ never converts numbers implicitly."
            )
        if expected.id == ts.string.id:
            return "Wrap the value with `string(...)` to build a String, or use a string literal."
        if expected.id == ts.bool.id:
            return "Use a comparison such as `x > 0` to produce a Bool."
        if expected.kind in ("list", "map", "set"):
            return f"Build it with a literal, for example `[...]`, or with the matching constructor."
        return "Change one side so both use the same type."

    def _check_expr(self, expr: ast.Expr, scope: Scope, expected: Ty | None) -> Ty:
        ts = self.store
        if isinstance(expr, ast.IntLit):
            if expr.suffix:
                return ts.make_builtin(_suffix_type(expr.suffix))
            if expected is not None and expected.is_numeric and not expected.is_float:
                return expected
            return ts.int
        if isinstance(expr, ast.FloatLit):
            if expr.suffix:
                return ts.make_builtin(_suffix_type(expr.suffix))
            if expected is not None and expected.is_numeric:
                return expected
            return ts.float
        if isinstance(expr, ast.StringLit):
            return ts.string
        if isinstance(expr, ast.StringInterp):
            for part in expr.parts:
                if not isinstance(part, ast.StringLit):
                    self.check_expr(part, scope)
            return ts.string
        if isinstance(expr, ast.CharLit):
            return ts.char
        if isinstance(expr, ast.BoolLit):
            return ts.bool
        if isinstance(expr, ast.UnitLit):
            return ts.unit
        if isinstance(expr, ast.Ident):
            return self._check_ident(expr, scope)
        if isinstance(expr, ast.SelfExpr):
            sym = scope.lookup("self")
            if sym is None:
                self.bag.error(
                    "E0232", "`self` can only be used inside a method", expr.span,
                    help="Declare the function inside `impl TypeName { ... }` to receive `self`.",
                )
                return ts.error
            return sym.ty or ts.error
        if isinstance(expr, ast.PathExpr):
            return self._check_path(expr, scope)
        if isinstance(expr, ast.Unary):
            return self._check_unary(expr, scope)
        if isinstance(expr, ast.Binary):
            return self._check_binary(expr, scope)
        if isinstance(expr, ast.Call):
            return self._check_call(expr, scope, expected)
        if isinstance(expr, ast.MethodCall):
            return self._check_method_call(expr, scope)
        if isinstance(expr, ast.Field):
            return self._check_field(expr, scope)
        if isinstance(expr, ast.Index):
            return self._check_index(expr, scope)
        if isinstance(expr, ast.RangeExpr):
            if expr.lo is not None:
                lo = self.check_expr(expr.lo, scope, expected=ts.int)
                self._expect(lo, ts.int, expr.lo.span, "range start")
            if expr.hi is not None:
                hi = self.check_expr(expr.hi, scope, expected=ts.int)
                self._expect(hi, ts.int, expr.hi.span, "range end")
            return ts.nominal("IntegerRange")
        if isinstance(expr, ast.IfExpr):
            return self._check_if(expr, scope)
        if isinstance(expr, ast.MatchExpr):
            return self._check_match(expr, scope)
        if isinstance(expr, ast.Block):
            return self._check_block(expr, scope)
        if isinstance(expr, ast.ListLit):
            elem_expected = None
            if expected is not None and expected.kind in ("list", "array"):
                elem_expected = ts.get(expected.args[0])
            elif expr.elem_type is not None:
                elem_expected = self._resolve_type(expr.elem_type, {})
            if not expr.elems:
                return ts.list_of(elem_expected or ts.fresh_var("T"))
            elem_ty = elem_expected or self.check_expr(expr.elems[0], scope)
            for item in expr.elems:
                item_ty = self.check_expr(item, scope, expected=elem_ty)
                if not self._compatible(elem_ty, item_ty):
                    self.bag.error(
                        "E0233",
                        f"list elements must all have the same type: expected {ts.display(elem_ty.id)} but found {ts.display(item_ty.id)}",
                        item.span,
                        help="Convert the element explicitly, or use a tuple for mixed values.",
                    )
                    elem_ty = ts.error
            return ts.list_of(elem_ty)
        if isinstance(expr, ast.TupleLit):
            elems = [self.check_expr(e, scope) for e in expr.elems]
            return ts.tuple_of(elems)
        if isinstance(expr, ast.StructLit):
            return self._check_struct_lit(expr, scope)
        if isinstance(expr, ast.MapLit):
            if not expr.entries and expected is not None and not expected.is_error:
                # `{}` is written for both empty maps and empty sets; the
                # annotation decides which one is meant.
                resolved = self._resolve_var(expected)
                if resolved.kind == "set":
                    return resolved
                if resolved.kind == "map":
                    return resolved
            key_ty = self.check_expr(expr.entries[0][0], scope) if expr.entries else ts.fresh_var("K")
            val_ty = self.check_expr(expr.entries[0][1], scope) if expr.entries else ts.fresh_var("V")
            for key, value in expr.entries:
                k = self.check_expr(key, scope, expected=key_ty)
                v = self.check_expr(value, scope, expected=val_ty)
                if not self._compatible(key_ty, k):
                    self.bag.error("E0234", "map keys must all have the same type", key.span)
                if not self._compatible(val_ty, v):
                    self.bag.error("E0235", "map values must all have the same type", value.span)
            return ts.map_of(key_ty, val_ty)
        if isinstance(expr, ast.SetLit):
            elem_ty = self.check_expr(expr.elems[0], scope) if expr.elems else ts.fresh_var("T")
            for elem in expr.elems[1:]:
                found = self.check_expr(elem, scope, expected=elem_ty)
                if not self._compatible(elem_ty, found):
                    self.bag.error("E0236", "set elements must all have the same type", elem.span)
            if not self._is_hashable(elem_ty):
                self.bag.error(
                    "E0237",
                    f"{ts.display(elem_ty.id)} values cannot be stored in a Set",
                    expr.span,
                    help="Sets hold Int, Float, String, Char, Bool or enumeration values.",
                )
            return ts.set_of(elem_ty)
        if isinstance(expr, ast.Lambda):
            param_tys: list[Ty] = []
            expected_params: list[Ty] = []
            expected_ret = None
            if expected is not None and expected.kind == "function":
                expected_params = [ts.get(a) for a in expected.args[:-1]]
                expected_ret = ts.get(expected.args[-1])
            for index, param in enumerate(expr.params):
                if param.type_ann is not None:
                    param_tys.append(self._resolve_type(param.type_ann, {}))
                elif index < len(expected_params) and not expected_params[index].is_error:
                    param_tys.append(self._resolve_var(expected_params[index]))
                else:
                    param_tys.append(ts.any)
            inner = Scope(scope)
            for param, ty in zip(expr.params, param_tys):
                sym = Symbol(param.name, SymbolKind.PARAMETER, ty, param.name_span, mutable=False)
                sym.is_copy = self._is_copy(ty)
                inner.define(sym)
            ret_declared = self._resolve_type(expr.ret, {}) if expr.ret else None
            if ret_declared is None:
                ret_declared = expected_ret if expected_ret is not None and not expected_ret.is_error else None
            body_ty = self.check_expr(expr.body, inner, expected=ret_declared)
            if ret_declared is not None:
                self._expect(body_ty, ret_declared, expr.body.span, "anonymous function result")
                body_ty = ret_declared
            return ts.fn_of(param_tys, body_ty)
        if isinstance(expr, ast.AwaitExpr):
            inner = self.check_expr(expr.value, scope)
            if inner.kind == "nominal" and inner.name == "Task" and inner.args:
                return ts.get(inner.args[0])
            if inner.is_error:
                return ts.error
            self.bag.error(
                "E0236",
                f"`await` needs a task but this is {ts.display(inner.id)}",
                expr.span,
                help="Call an `async function` to get a task, then `await` it.",
            )
            return ts.error
        if isinstance(expr, ast.SpawnExpr):
            inner = self.check_expr(expr.value, scope)
            return ts.nominal("Task", [inner])
        if isinstance(expr, ast.Cast):
            return self._check_cast(expr, scope)
        if isinstance(expr, ast.TryPropagate):
            return self._check_try(expr, scope)
        if isinstance(expr, ast.GenericRef):
            inner = self.check_expr(expr.target, scope)
            return inner
        if isinstance(expr, ast.NamedArg):
            return self.check_expr(expr.value, scope)
        self.bag.error("E0237", f"unsupported expression {type(expr).__name__}", expr.span)
        return ts.error

    def _check_ident(self, expr: ast.Ident, scope: Scope) -> Ty:
        ts = self.store
        sym = scope.lookup(expr.name)
        if sym is not None:
            scope.mark_used(expr.name)
            if sym.moved:
                self.bag.error(
                    "E0238",
                    f"`{expr.name}` has been moved and can no longer be used",
                    expr.span,
                    help="Value types such as `String` and `Int` copy automatically; collections move. "
                    "Clone the value with `.clone()` before moving it, or restructure the code.",
                )
            if sym.kind is SymbolKind.VARIANT:
                return self._variant_type(sym.variant_of or "", sym.name)
            return sym.ty or ts.error
        global_sym = self.globals.get(expr.name)
        if global_sym is not None:
            if global_sym.kind is SymbolKind.VARIANT:
                return self._variant_type(global_sym.variant_of or "", global_sym.name)
            if global_sym.kind is SymbolKind.MODULE:
                self.bag.error(
                    "E0239",
                    f"`{expr.name}` is a module and cannot be used as a value",
                    expr.span,
                    help=f"Call one of its functions, for example `{expr.name}.something(...)`.",
                )
                return ts.error
            if global_sym.ty is not None:
                return global_sym.ty
            return ts.error
        names = list(scope.symbols) + list(self.globals)
        suggestion = difflib.get_close_matches(expr.name, names, n=1)
        self.bag.error(
            "E0240",
            f"cannot find `{expr.name}` in this scope",
            expr.span,
            help=f"Did you mean `{suggestion[0]}`?" if suggestion else "Declare it first, for example `let name = value`.",
        )
        return ts.error

    def _variant_type(self, enum_name: str, variant: str) -> Ty:
        ts = self.store
        if enum_name == "Option":
            return ts.optional_of(ts.fresh_var("T"))
        if enum_name == "Result":
            return ts.result_of(ts.fresh_var("T"), ts.fresh_var("E"))
        info = self.enums.get(enum_name)
        if info is None:
            return ts.error
        args = [ts.fresh_var(p) for p in info.type_params]
        return ts.nominal(enum_name, args)

    def _check_path(self, expr: ast.PathExpr, scope: Scope) -> Ty:
        ts = self.store
        module_name = ".".join(expr.segments[:-1])
        last = expr.segments[-1]
        head_sym = scope.lookup(expr.segments[0]) or self.globals.get(expr.segments[0])
        if (
            len(expr.segments) == 2
            and head_sym is not None
            and head_sym.kind is SymbolKind.MODULE
            and isinstance(head_sym.decl, ModuleInfo)
        ):
            exported = head_sym.decl.exports.get(last)
            if exported is not None:
                if exported.kind is SymbolKind.VARIANT:
                    return self._variant_type(exported.variant_of or "", exported.name)
                if exported.ty is not None:
                    return exported.ty
                return ts.error
        exported = self._module_export(module_name, last)
        if exported is not None:
            if exported.kind is SymbolKind.VARIANT:
                return self._variant_type(exported.variant_of or "", exported.name)
            if exported.ty is not None:
                return exported.ty
            return ts.error
        enum_name = ".".join(expr.segments[:-1])
        enum_info = self.enums.get(enum_name)
        if enum_info is not None:
            if last not in enum_info.variants:
                suggestion = difflib.get_close_matches(last, list(enum_info.variants), n=1)
                self.bag.error(
                    "E0241",
                    f"enumeration `{enum_name}` has no variant `{last}`",
                    expr.span,
                    help=f"Did you mean `{suggestion[0]}`?" if suggestion else "Check the variant names.",
                )
                return ts.error
            args = [ts.fresh_var(p) for p in enum_info.type_params]
            if enum_name == "Option":
                return ts.optional_of(args[0])
            if enum_name == "Result":
                return ts.result_of(args[0], args[1])
            return ts.nominal(enum_name, args)
        # Value expression such as `player.health`: rewrite as field access.
        head = scope.lookup(expr.segments[0]) or self.globals.get(expr.segments[0])
        if head is None or head.kind in (SymbolKind.VARIABLE, SymbolKind.PARAMETER, SymbolKind.CONSTANT):
            receiver: ast.Expr = ast.Ident(expr.segments[0], expr.segments[0])
            for index, segment in enumerate(expr.segments[1:]):
                span = expr.segment_spans[index + 1] if index + 1 < len(expr.segment_spans) else expr.span
                receiver = ast.Field(receiver.span.merge(span), receiver, segment, span)
            return self.check_expr(receiver, scope)
        if head.kind is SymbolKind.MODULE:
            self.bag.error(
                "E0242",
                f"module `{module_name}` has no member `{last}`",
                expr.segment_spans[-1] if expr.segment_spans else expr.span,
                help="Check the spelling, or read the module documentation.",
            )
            return ts.error
        if head.kind in (SymbolKind.STRUCT, SymbolKind.ENUM):
            self.bag.error(
                "E0243",
                f"`{'.'.join(expr.segments)}` is not a value",
                expr.span,
                help="Construct a value instead, for example `Type { field: value }`.",
            )
            return ts.error
        self.bag.error(
            "E0244",
            f"cannot resolve `{'.'.join(expr.segments)}`",
            expr.span,
            help="Import the module that declares it, for example `import std.math`.",
        )
        return ts.error

    def _check_unary(self, expr: ast.Unary, scope: Scope) -> Ty:
        ts = self.store
        operand = self.check_expr(expr.operand, scope)
        if operand.is_error:
            return ts.error
        if expr.op == "-":
            if not operand.is_numeric:
                self.bag.error(
                    "E0245",
                    f"cannot negate {ts.display(operand.id)}",
                    expr.span,
                    help="Unary `-` works on numbers only.",
                )
                return ts.error
            return operand
        if expr.op == "!":
            self._expect(operand, ts.bool, expr.operand.span, "logical not")
            return ts.bool
        if expr.op == "~":
            if not operand.is_integer:
                self.bag.error("E0246", f"cannot apply `~` to {ts.display(operand.id)}", expr.span)
                return ts.error
            return operand
        return operand

    def _binary_result(self, op: str, left: Ty, right: Ty, span: Span) -> Ty:
        ts = self.store
        if left.is_error or right.is_error:
            return ts.error
        if op in ("==", "!="):
            if op == "==" and left.kind == "nominal" and right.kind == "nominal" and left.name != right.name:
                return ts.error
            return ts.bool
        if op in ("<", "<=", ">", ">="):
            if left.is_type_var or right.is_type_var:
                # Ordering on a generic parameter is resolved when it is
                # instantiated; the bound is `Comparable` in the prelude.
                return ts.bool
            if left.is_numeric and right.is_numeric:
                self._expect(right, left, span, "comparison")
                return ts.bool
            if left.id == right.id and left.id in (ts.string.id, ts.char.id):
                return ts.bool
            self.bag.error(
                "E0247",
                f"cannot compare {ts.display(left.id)} with {ts.display(right.id)}",
                span,
                help="Both sides must be numbers of the same type, or both strings.",
            )
            return ts.error
        if op in ("&&", "||"):
            self._expect(left, ts.bool, span, "logical operator")
            self._expect(right, ts.bool, span, "logical operator")
            return ts.bool
        if op == "+" and left.id == ts.string.id and right.id == ts.string.id:
            return ts.string
        if op == "+" and left.kind == "list" and right.kind == "list":
            return left
        if op in ("&", "|", "^"):
            if left.is_integer and right.is_integer:
                return left
            self.bag.error(
                "E0248", f"bitwise `{op}` needs integer operands, not {ts.display(left.id)}", span
            )
            return ts.error
        if op in ("<<", ">>"):
            if left.is_integer and right.is_integer:
                return left
            self.bag.error("E0249", f"shift operators need integer operands", span)
            return ts.error
        if op in ("+", "-", "*", "/", "%", "**"):
            if left.is_numeric and right.is_numeric:
                if left.id != right.id:
                    self.bag.error(
                        "E0250",
                        f"cannot apply `{op}` to {ts.display(left.id)} and {ts.display(right.id)}",
                        span,
                        help="Convert one side explicitly, for example `Int(x) + y` or `Float(x) / y`.",
                    )
                    return ts.error
                if op == "%" and left.is_float:
                    self.bag.error(
                        "E0251",
                        "`%` is only defined for integers",
                        span,
                        help="Use `math.mod(a, b)` for floating-point remainders.",
                    )
                    return ts.error
                if op == "/" and left.is_integer:
                    return left
                return left
            self.bag.error(
                "E0252",
                f"cannot apply `{op}` to {ts.display(left.id)} and {ts.display(right.id)}",
                span,
                help="Arithmetic works on numbers; use `+` to join two strings.",
            )
            return ts.error
        self.bag.error("E0253", f"unknown operator `{op}`", span)
        return ts.error

    def _check_binary(self, expr: ast.Binary, scope: Scope) -> Ty:
        ts = self.store
        left = self.check_expr(expr.left, scope)
        right = self.check_expr(expr.right, scope, expected=left if left.is_numeric else None)
        if left.is_error or right.is_error:
            return ts.error if not (expr.op in ("&&", "||")) else ts.bool
        if expr.op == "&&" or expr.op == "||":
            self._expect(left, ts.bool, expr.left.span, "logical operator")
            self._expect(right, ts.bool, expr.right.span, "logical operator")
            return ts.bool
        if expr.op in ("==", "!="):
            if left.id != right.id and not (left.is_error or right.is_error):
                if not (self._compatible(left, right) or self._compatible(right, left)):
                    self.bag.error(
                        "E0254",
                        f"cannot compare {ts.display(left.id)} with {ts.display(right.id)}",
                        expr.span,
                        help="Both sides of a comparison must have the same type.",
                    )
            return ts.bool
        return self._binary_result(expr.op, left, right, expr.span)

    def _check_if(self, expr: ast.IfExpr, scope: Scope) -> Ty:
        ts = self.store
        cond = self.check_expr(expr.cond, scope)
        self._expect(
            cond, ts.bool, expr.cond.span, "if condition",
            cond_msg="conditions must be Bool; use a comparison such as `x > 0`",
        )
        then_ty = self._check_block(expr.then_block, scope)
        if expr.else_branch is None:
            if not (self._compatible(ts.unit, then_ty) or then_ty.is_never):
                self.bag.error(
                    "E0255",
                    "this `if` has no `else` branch but produces a value",
                    expr.then_block.span,
                    help="Add an `else` branch, or make the last expression a statement by using `return` inside.",
                )
            return ts.unit
        else_ty = self.check_expr(expr.else_branch, scope, expected=then_ty if not then_ty.is_never else None)
        if then_ty.is_never:
            return else_ty
        if else_ty.is_never:
            return then_ty
        if not self._compatible(then_ty, else_ty):
            self.bag.error(
                "E0256",
                f"the `if` and `else` branches produce different types: {ts.display(then_ty.id)} and {ts.display(else_ty.id)}",
                expr.span,
                help="Both branches of an `if` expression must produce the same type.",
            )
            return ts.error
        return then_ty

    # -- match ----------------------------------------------------------
    def _check_match(self, expr: ast.MatchExpr, scope: Scope) -> Ty:
        ts = self.store
        subject = self.check_expr(expr.subject, scope)
        body_ty: Ty | None = None
        covered: set[str] = set()
        saw_wildcard = False
        for arm in expr.arms:
            arm_scope = Scope(scope)
            if saw_wildcard:
                self.bag.warning(
                    "W0401",
                    "this match arm can never run because a previous arm already matched everything",
                    arm.span.merge(arm.pattern.span) if arm.span else arm.pattern.span,
                    help="Remove the arm, or move it above the catch-all pattern.",
                )
            names: dict[str, Ty] = {}
            self._check_pattern(arm.pattern, subject, arm_scope, names)
            for name, ty in names.items():
                arm_scope.define(Symbol(name, SymbolKind.VARIABLE, ty, arm.pattern.span))
            if isinstance(arm.pattern, (ast.WildcardPattern, ast.BindingPattern)):
                saw_wildcard = True
            self._collect_coverage(arm.pattern, subject, covered)
            if arm.guard is not None:
                guard_ty = self.check_expr(arm.guard, arm_scope)
                self._expect(guard_ty, ts.bool, arm.guard.span, "match guard")
            ty = self.check_expr(arm.body, arm_scope, expected=body_ty)
            if body_ty is None:
                body_ty = ty
            elif not self._compatible(body_ty, ty) and not ty.is_never:
                self.bag.error(
                    "E0257",
                    f"match arms produce different types: {ts.display(body_ty.id)} and {ts.display(ty.id)}",
                    arm.body.span,
                    help="Every arm of a `match` must produce the same type.",
                )
        self._check_exhaustive(subject, expr, covered, saw_wildcard)
        return body_ty or ts.unit

    def _collect_coverage(self, pattern: ast.Pattern, subject: Ty, covered: set[str]) -> None:
        if isinstance(pattern, ast.VariantPattern):
            covered.add(pattern.path[-1])
        elif isinstance(pattern, ast.OrPattern):
            for alternative in pattern.alternatives:
                self._collect_coverage(alternative, subject, covered)
        elif isinstance(pattern, ast.LiteralPattern):
            covered.add(str(pattern.value))
        elif isinstance(pattern, ast.RangePattern):
            covered.add("<range>")
        elif isinstance(pattern, (ast.WildcardPattern, ast.BindingPattern)):
            covered.add("*")
        elif isinstance(pattern, ast.StructPattern):
            covered.add(".".join(pattern.path))

    def _check_exhaustive(self, subject: Ty, expr: ast.MatchExpr, covered: set[str], saw_wildcard: bool) -> None:
        ts = self.store
        if saw_wildcard or "*" in covered:
            return
        if subject.is_error:
            return
        if subject.kind == "optional":
            missing = [v for v in ("Some", "None") if v not in covered]
            if missing:
                self._missing_match(expr, subject, missing)
            return
        if subject.kind == "result":
            missing = [v for v in ("Ok", "Err") if v not in covered]
            if missing:
                self._missing_match(expr, subject, missing)
            return
        if subject.kind in ("nominal", "builtin"):
            info = self.enums.get(subject.name)
            if info is not None:
                missing = [v for v in info.variants if v not in covered]
                if missing:
                    self._missing_match(expr, subject, missing)
                return
        if subject.id == ts.bool.id:
            missing = [v for v, key in (("true", "True"), ("false", "False")) if key not in covered and v not in covered]
            if missing:
                self._missing_match(expr, subject, missing)
            return
        self.bag.error(
            "E0258",
            f"this `match` does not cover every possible {ts.display(subject.id)}",
            expr.span,
            help="Add a `_ => ...` arm to handle the remaining values.",
        )

    def _missing_match(self, expr: ast.MatchExpr, subject: Ty, missing: list[str]) -> None:
        rendered = ", ".join(f"`{m}`" for m in missing)
        self.bag.error(
            "E0258",
            f"this `match` does not handle {rendered}",
            expr.span,
            label="missing cases",
            help=f"Add an arm for {rendered}, or a `_ => ...` arm to cover everything else.",
        )

    def _check_pattern(self, pattern: ast.Pattern, subject: Ty, scope: Scope, names: dict[str, Ty]) -> None:
        ts = self.store
        if isinstance(pattern, ast.WildcardPattern):
            return
        if isinstance(pattern, ast.BindingPattern):
            if pattern.name != "_":
                names[pattern.name] = subject
            return
        if isinstance(pattern, ast.LiteralPattern):
            expected = {
                "int": ts.int, "float": ts.float, "string": ts.string, "char": ts.char, "bool": ts.bool,
            }[pattern.literal_kind]
            if not subject.is_error and not self._compatible(subject, expected):
                self.bag.error(
                    "E0259",
                    f"this pattern has type {ts.display(expected.id)} but the value being matched is {ts.display(subject.id)}",
                    pattern.span,
                )
            return
        if isinstance(pattern, ast.RangePattern):
            self.check_expr(pattern.lo, scope)
            hi_ty = self.check_expr(pattern.hi, scope)
            if not subject.is_error and not subject.is_numeric:
                self.bag.error("E0260", "range patterns need a numeric value", pattern.span)
            return
        if isinstance(pattern, ast.VariantPattern):
            enum_name = ".".join(pattern.path[:-1]) if len(pattern.path) > 1 else subject.name
            variant = pattern.path[-1]
            if subject.kind == "optional":
                enum_name = "Option"
            elif subject.kind == "result":
                enum_name = "Result"
            info = self.enums.get(enum_name)
            if info is None:
                self.bag.error("E0261", f"`{variant}` is not a variant of {ts.display(subject.id)}", pattern.span)
                return
            if variant not in info.variants:
                suggestion = difflib.get_close_matches(variant, list(info.variants), n=1)
                self.bag.error(
                    "E0262",
                    f"`{enum_name}` has no variant `{variant}`",
                    pattern.span,
                    help=f"Did you mean `{suggestion[0]}`?" if suggestion else "Check the variant names.",
                )
                return
            payload = info.variants[variant]
            if len(payload) != len(pattern.args):
                self.bag.error(
                    "E0263",
                    f"variant `{variant}` carries {len(payload)} value(s) but the pattern binds {len(pattern.args)}",
                    pattern.span,
                )
                return
            substitutions = self._enum_substitutions(subject, info)
            for sub_pattern, sub_ty in zip(pattern.args, payload):
                resolved = self._substitute(sub_ty, substitutions) if substitutions else sub_ty
                self._check_pattern(sub_pattern, resolved, scope, names)
            return
        if isinstance(pattern, ast.TuplePattern):
            if subject.kind == "tuple":
                if len(subject.args) != len(pattern.elems):
                    self.bag.error(
                        "E0264",
                        f"this tuple has {len(subject.args)} element(s) but the pattern lists {len(pattern.elems)}",
                        pattern.span,
                    )
                    return
                for sub, tyid in zip(pattern.elems, subject.args):
                    self._check_pattern(sub, ts.get(tyid), scope, names)
            elif not subject.is_error:
                self.bag.error("E0265", f"cannot destructure {ts.display(subject.id)} as a tuple", pattern.span)
            return
        if isinstance(pattern, ast.StructPattern):
            struct = self.structs.get(".".join(pattern.path))
            if struct is None:
                self.bag.error("E0266", f"unknown structure `{'.'.join(pattern.path)}`", pattern.span)
                return
            substitutions = self._struct_substitutions(subject, struct)
            declared = {name: ty for name, ty, _ in struct.fields}
            for fname, sub in pattern.fields:
                if fname not in declared:
                    self.bag.error(
                        "E0267", f"structure `{struct.name}` has no field `{fname}`", pattern.span
                    )
                    continue
                ty = self._substitute(declared[fname], substitutions)
                self._check_pattern(sub, ty, scope, names)
            return
        if isinstance(pattern, ast.ListPattern):
            elem_ty = ts.get(subject.args[0]) if subject.kind in ("list", "array") and subject.args else ts.any
            for sub in pattern.elems:
                self._check_pattern(sub, elem_ty, scope, names)
            return
        if isinstance(pattern, ast.OrPattern):
            base: dict[str, Ty] | None = None
            for alternative in pattern.alternatives:
                local: dict[str, Ty] = {}
                self._check_pattern(alternative, subject, scope, local)
                if base is None:
                    base = local
                elif set(base) != set(local):
                    self.bag.error(
                        "E0268",
                        "every alternative of an `or` pattern must bind the same names",
                        alternative.span,
                        help="Rename the bindings so all alternatives introduce identical names.",
                    )
            for name, ty in (base or {}).items():
                names[name] = ty
            return

    def _struct_substitutions(self, subject: Ty, struct: StructInfo) -> dict[str, Ty]:
        result: dict[str, Ty] = {}
        if subject.kind == "nominal" and subject.args and len(subject.args) == len(struct.type_params):
            for param, arg in zip(struct.type_params, subject.args):
                result[param] = self.store.get(arg)
        return result

    def _enum_substitutions(self, subject: Ty, info: EnumInfo) -> dict[int, Ty]:
        result: dict[int, Ty] = {}
        if subject.kind in ("optional", "result") and subject.args:
            if subject.kind == "optional" and info.type_params:
                result[info.type_params[0]] = self.store.get(subject.args[0])
            elif subject.kind == "result" and len(subject.args) == 2:
                result[info.type_params[0]] = self.store.get(subject.args[0])
                result[info.type_params[1]] = self.store.get(subject.args[1])
            return result
        if subject.kind == "nominal" and subject.args and len(subject.args) == len(info.type_params):
            for param, arg in zip(info.type_params, subject.args):
                result[param] = self.store.get(arg)
        return result

    # -- calls ----------------------------------------------------------
    def _check_call(self, expr: ast.Call, scope: Scope, expected: Ty | None = None) -> Ty:
        ts = self.store
        callee = expr.callee
        # Variant constructors: Some(x), Ok(x), Err(e), None
        if isinstance(callee, ast.Ident) and callee.name in self.globals:
            sym = self.globals[callee.name]
            if sym.kind is SymbolKind.VARIANT:
                return self._check_variant_ctor(callee.name, sym.variant_of or "", expr, scope, expected)
        if isinstance(callee, ast.Field):
            path = _as_path(callee.receiver)
            if path is not None and len(path) == 1:
                root = path[0]
                if root in self.enums and callee.name in self.enums[root].variants:
                    return self._check_variant_ctor(callee.name, root, expr, scope, expected)
                root_sym = scope.lookup(root) or self.globals.get(root)
                if root_sym is not None and root_sym.kind is SymbolKind.MODULE:
                    module = root_sym.decl
                    exported = module.exports.get(callee.name) if isinstance(module, ModuleInfo) else None
                    if exported is not None and exported.ty is not None and exported.ty.kind == "function":
                        return self._call_value(exported.ty, expr, scope)
        if isinstance(callee, ast.PathExpr):
            variant_name = callee.segments[-1]
            enum_name = ".".join(callee.segments[:-1])
            if enum_name in self.enums:
                return self._check_variant_ctor(variant_name, enum_name, expr, scope, expected)
        # Empty collection constructors: List(), Map(), Set()
        if (
            isinstance(callee, ast.Ident)
            and callee.name in ("List", "Map", "Set")
            and callee.name not in self.structs
            and callee.name not in self.enums
        ):
            return self._check_empty_collection(callee.name, expr, scope, expected)
        # Type conversions: Int(x), Float(x), String(x)
        if isinstance(callee, ast.Ident) and callee.name in PRIMITIVE_NAMES and callee.name not in ("Unit", "Any"):
            return self._check_conversion(callee.name, expr, scope)
        if isinstance(callee, ast.GenericRef):
            target = callee.target
            type_args = [self._resolve_type(t, {}) for t in callee.type_args]
            for type_arg in type_args:
                resolved = self._resolve_var(type_arg)
                if resolved.is_error and type_arg.is_error:
                    return ts.error
            type_args = [self._resolve_var(t) for t in type_args]
            if isinstance(target, ast.Ident):
                return self._check_function_call(target.name, expr, scope, explicit_type_args=type_args)
            self.bag.error("E0269", "type arguments can only be applied to a function name", expr.span)
            return ts.error
        if isinstance(callee, ast.Ident):
            name = callee.name
            local = scope.lookup(name)
            if local is not None and local.kind in (SymbolKind.VARIABLE, SymbolKind.PARAMETER):
                scope.mark_used(name)
                fn_ty = local.ty
                return self._call_value(fn_ty, expr, scope)
            if local is not None and local.kind is SymbolKind.FUNCTION and local.decl is not None:
                return self._check_function_call(local.decl.name, expr, scope)
            if self._function_in(name, self.current_module) is not None:
                return self._check_function_call(name, expr, scope)
            if name in self.globals and self.globals[name].kind is SymbolKind.BUILTIN:
                return self._check_builtin(name, expr, scope)
            if (
                name in ("int", "float", "string", "bool", "char", "len")
                and name in self.globals
                and self.globals[name].kind is SymbolKind.MODULE
            ):
                # `string(x)` is the builtin conversion even when `std.string`
                # is imported under its own name; module members need a field.
                return self._check_builtin(name, expr, scope)
            if name in self.globals and self.globals[name].kind is SymbolKind.FUNCTION:
                return self._check_function_call(name, expr, scope)
            sym = self.globals.get(name)
            if sym is not None and sym.ty is not None:
                return self._call_value(sym.ty, expr, scope)
            suggestion = difflib.get_close_matches(name, list(self.functions) + list(self.globals), n=1)
            self.bag.error(
                "E0270",
                f"cannot find a function named `{name}`",
                callee.span,
                help=f"Did you mean `{suggestion[0]}`?" if suggestion else "Declare the function before calling it.",
            )
            return ts.error
        fn_ty = self.check_expr(callee, scope)
        return self._call_value(fn_ty, expr, scope)

    def _call_value(self, fn_ty: Ty, expr, scope: Scope, module_name: str | None = None) -> Ty:
        ts = self.store
        if fn_ty is None or fn_ty.is_error:
            for arg in expr.args:
                self.check_expr(arg, scope)
            return ts.error
        if fn_ty.kind != "function":
            self.bag.error(
                "E0271",
                f"this value of type {ts.display(fn_ty.id)} cannot be called",
                expr.callee.span if isinstance(expr, ast.Call) else getattr(expr, "method_span", expr.span),
                help="Only functions and anonymous functions can be called.",
            )
            return ts.error
        params = [ts.get(a) for a in fn_ty.args[:-1]]
        ret = ts.get(fn_ty.args[-1])
        self._check_args(params, ret, expr, scope, has_defaults=0, variadic=False)
        return ret

    def _check_empty_collection(self, name: str, expr: ast.Call, scope: Scope, expected: Ty | None) -> Ty:
        """`List()`, `Map()` and `Set()` build empty collections of the expected type."""
        ts = self.store
        if expr.args:
            self.bag.error(
                "E0312",
                f"`{name}()` takes no arguments",
                expr.span,
                help=f"Write the elements in a literal: `[...]`.",
            )
            for arg in expr.args:
                self.check_expr(arg, scope)
            return ts.error
        if expected is None:
            return ts.error
        resolved = self._resolve_var(expected)
        want = {"List": "list", "Map": "map", "Set": "set"}[name]
        if resolved.kind == want:
            return resolved
        if resolved.is_error:
            return ts.error
        self.bag.error(
            "E0313",
            f"`{name}()` produces {name}<...>, but {ts.display(resolved.id)} was expected",
            expr.span,
            help="Annotate the binding, for example `let items: List<Int> = List()`.",
        )
        return ts.error

    def _check_conversion(self, name: str, expr: ast.Call, scope: Scope) -> Ty:
        ts = self.store
        target = ts.make_builtin(name)
        if len(expr.args) != 1:
            self.bag.error(
                "E0272",
                f"`{name}(...)` takes exactly one argument",
                expr.span,
                help=f"Write `{name}(value)`.",
            )
            for arg in expr.args:
                self.check_expr(arg, scope)
            return target
        arg_ty = self.check_expr(expr.args[0], scope)
        if arg_ty.is_error:
            return target
        if name.endswith("Int") or name == "Int" or name in ("UInt8", "UInt16", "UInt32", "UInt64", "Int8", "Int16", "Int32", "Int64"):
            if not (arg_ty.is_numeric or arg_ty.id in (ts.string.id, ts.char.id, ts.bool.id)):
                self.bag.error(
                    "E0273",
                    f"cannot convert {ts.display(arg_ty.id)} to {name}",
                    expr.args[0].span,
                    help="Numbers, `String`, `Char` and `Bool` can be converted to integers.",
                )
            return target
        if name.startswith("Float"):
            if not (arg_ty.is_numeric or arg_ty.id == ts.string.id):
                self.bag.error(
                    "E0274", f"cannot convert {ts.display(arg_ty.id)} to {name}", expr.args[0].span
                )
            return target
        if name == "String":
            return target
        if name == "Bool":
            if not (arg_ty.id in (ts.string.id, ts.int.id) or arg_ty.is_integer):
                self.bag.error(
                    "E0275", f"cannot convert {ts.display(arg_ty.id)} to Bool", expr.args[0].span
                )
            return target
        if name == "Char":
            if not arg_ty.is_integer:
                self.bag.error(
                    "E0276", f"cannot convert {ts.display(arg_ty.id)} to Char", expr.args[0].span,
                    help="`Char(code)` needs an integer Unicode code point.",
                )
            return target
        return target

    def _check_variant_ctor(
        self, variant: str, enum_name: str, expr: ast.Call, scope: Scope, expected: Ty | None = None
    ) -> Ty:
        ts = self.store
        info = self.enums.get(enum_name)
        if info is None:
            return ts.error
        payload = info.variants.get(variant)
        if payload is None:
            self.bag.error("E0277", f"`{enum_name}` has no variant `{variant}`", expr.span)
            return ts.error
        substitutions: dict[str, Ty] = {}
        if expected is not None and not expected.is_error:
            expected_vars = self._match_enum_shape(expected, enum_name, info)
            substitutions.update(expected_vars)
        for p in info.type_params:
            substitutions.setdefault(p, ts.fresh_var(p))
        instantiated = [self._substitute(pty, substitutions) for pty in payload]
        args = [self.check_expr(a, scope) for a in expr.args]
        if len(args) != len(payload):
            self.bag.error(
                "E0278",
                f"variant `{variant}` carries {len(payload)} value(s) but {len(args)} were given",
                expr.span,
            )
        for index, (arg_ty, param_ty) in enumerate(zip(args, instantiated)):
            self._expect(arg_ty, param_ty, expr.args[index].span, f"argument {index + 1} of `{variant}`")
            self._unify_generic(param_ty, arg_ty, info.type_params, substitutions)
        bound = [self._substitute(ts.type_var(p), substitutions) for p in info.type_params]
        if enum_name == "Option":
            return ts.optional_of(bound[0] if bound else ts.fresh_var("T"))
        if enum_name == "Result":
            ok_ty = bound[0] if bound else ts.fresh_var("T")
            err_ty = bound[1] if len(bound) > 1 else ts.fresh_var("E")
            return ts.result_of(ok_ty, err_ty)
        return ts.nominal(enum_name, bound)

    def _match_enum_shape(self, expected: Ty, enum_name: str, info: EnumInfo) -> dict[str, Ty]:
        """Bind an enum's type parameters from the expected type."""
        ts = self.store
        result: dict[str, Ty] = {}
        if enum_name == "Option":
            inner = ts.get(expected.args[0]) if expected.kind == "optional" else ts.get(expected.args[0]) if expected.kind == "result" and expected.args else None
            if expected.kind == "optional" and info.type_params:
                result[info.type_params[0]] = ts.get(expected.args[0])
            return result
        if enum_name == "Result":
            if expected.kind == "result" and len(info.type_params) == 2:
                result[info.type_params[0]] = ts.get(expected.args[0])
                result[info.type_params[1]] = ts.get(expected.args[1])
            return result
        if expected.kind == "nominal" and expected.name == enum_name and expected.args:
            for param, arg in zip(info.type_params, expected.args):
                result[param] = ts.get(arg)
        return result

    def _check_function_call(
        self,
        name: str,
        expr: ast.Call,
        scope: Scope,
        explicit_type_args: list[Ty] | None = None,
    ) -> Ty:
        ts = self.store
        info = self._function_in(name, self.current_module)
        if info is None:
            # Imported function through a module alias?
            sym = self.globals.get(name)
            if sym is not None and sym.ty is not None and sym.ty.kind == "function":
                return self._call_value(sym.ty, expr, scope)
            self.bag.error("E0279", f"cannot find function `{name}`", expr.span)
            return ts.error
        type_params = info.type_params
        substitutions: dict[str, Ty] = {}
        if explicit_type_args:
            if len(explicit_type_args) != len(type_params):
                self.bag.error(
                    "E0280",
                    f"`{name}` expects {len(type_params)} type argument(s) but {len(explicit_type_args)} were given",
                    expr.span,
                )
            for param, ty in zip(type_params, explicit_type_args):
                substitutions[param] = ty
        for param in type_params:
            substitutions.setdefault(param, ts.fresh_var(param))
        params = [self._substitute(ty, substitutions) for ty in info.param_tys]
        ret = self._substitute(info.ret, substitutions)
        arg_types = self._check_args(
            params, ret, expr, scope, info.has_defaults, info.variadic, type_params=type_params, substitutions=substitutions
        )
        # Infer unbound type parameters from the arguments.
        for param_ty, arg_ty in zip(params, arg_types):
            self._unify_generic(param_ty, arg_ty, type_params, substitutions)
        ret = self._resolve_var(self._substitute(info.ret, substitutions))
        params = [self._resolve_var(self._substitute(ty, substitutions)) for ty in info.param_tys]
        for index, (param_ty, arg_ty) in enumerate(zip(params, arg_types)):
            if not self._compatible(param_ty, arg_ty) and not arg_ty.is_error:
                self.bag.error(
                    "E0281",
                    f"argument {index + 1} of `{name}` expects {ts.display(param_ty.id)} but {ts.display(arg_ty.id)} was given",
                    expr.args[index].span if index < len(expr.args) else expr.span,
                    help=self._mismatch_help(param_ty, arg_ty),
                )
        if info.decl is not None and info.decl.is_async:
            return ts.nominal("Task", [ret])
        return ret

    def _unify_generic(self, param_ty: Ty, arg_ty: Ty, type_params: list[str], subs: dict[str, Ty]) -> None:
        if arg_ty.is_error:
            return
        if param_ty.kind == "var" and param_ty.name in type_params:
            current = subs.get(param_ty.name)
            if current is not None and current.kind == "var":
                subs[param_ty.name] = arg_ty
            return
        if param_ty.kind in ("list", "array", "optional", "set") and arg_ty.kind == param_ty.kind and param_ty.args and arg_ty.args:
            self._unify_generic(self.store.get(param_ty.args[0]), self.store.get(arg_ty.args[0]), type_params, subs)
            return
        if param_ty.kind == "map" and arg_ty.kind == "map" and len(param_ty.args) == 2 and len(arg_ty.args) == 2:
            self._unify_generic(self.store.get(param_ty.args[0]), self.store.get(arg_ty.args[0]), type_params, subs)
            self._unify_generic(self.store.get(param_ty.args[1]), self.store.get(arg_ty.args[1]), type_params, subs)
            return
        if param_ty.kind == "result" and arg_ty.kind == "result":
            self._unify_generic(self.store.get(param_ty.args[0]), self.store.get(arg_ty.args[0]), type_params, subs)
            self._unify_generic(self.store.get(param_ty.args[1]), self.store.get(arg_ty.args[1]), type_params, subs)
            return
        if param_ty.kind == "function" and arg_ty.kind == "function":
            for a, b in zip(param_ty.args, arg_ty.args):
                self._unify_generic(self.store.get(a), self.store.get(b), type_params, subs)
            return

    def _check_args(
        self,
        params: list[Ty],
        ret: Ty,
        expr: ast.Call,
        scope: Scope,
        has_defaults: int,
        variadic: bool,
        type_params: list[str] | None = None,
        substitutions: dict[str, Ty] | None = None,
    ) -> list[Ty]:
        ts = self.store
        positional: list[ast.Expr] = []
        named: dict[str, ast.Expr] = {}
        for arg in expr.args:
            if isinstance(arg, ast.NamedArg):
                named[arg.name] = arg.value
            else:
                positional.append(arg)
        minimum = len(params) - has_defaults
        if variadic:
            minimum -= 1
        if len(positional) + len(named) < minimum:
            self.bag.error(
                "E0282",
                f"this call needs at least {minimum} argument(s) but {len(positional) + len(named)} were given",
                expr.span,
            )
        if not variadic and len(positional) > len(params):
            extra = expr.args[len(params)] if len(expr.args) > len(params) else expr
            self.bag.error(
                "E0283",
                f"this call takes {len(params)} argument(s) but {len(positional)} were given",
                extra.span,
                help="Remove the extra argument or change the function signature.",
            )
        result: list[Ty] = []
        for index, arg in enumerate(positional):
            if index < len(params):
                expected = params[index]
                if variadic and index == len(params) - 1:
                    expected = params[-1]
                result.append(self.check_expr(arg, scope, expected=expected))
            else:
                result.append(self.check_expr(arg, scope))
        if named and not variadic:
            # Named arguments must match declared parameter names when known.
            for name, arg in named.items():
                result.append(self.check_expr(arg, scope))
        for arg in named.values():
            if arg not in positional:
                pass
        return result

    def _check_builtin(self, name: str, expr: ast.Call, scope: Scope) -> Ty:
        ts = self.store
        sym = self.globals[name]
        arities = {
            "print": (0, 1_000_000),
            "print_error": (0, 1_000_000),
            "panic": (0, 1_000_000),
            "read_line": (0, 0),
            "input": (1, 1),
            "assert": (1, 2),
            "int": (1, 1), "float": (1, 1), "string": (1, 1), "bool": (1, 1),
            "char": (1, 1), "byte": (1, 1), "len": (1, 1),
        }
        low, high = arities.get(name, (0, 0))
        if not (low <= len(expr.args) <= high):
            self.bag.error(
                "E0284",
                f"`{name}` takes {low if low == high else f'{low} to {high}'} argument(s) but {len(expr.args)} were given",
                expr.span,
            )
        for index, arg in enumerate(expr.args):
            if isinstance(arg, ast.NamedArg):
                self.bag.error("E0285", f"`{name}` does not take named arguments", arg.span)
                self.check_expr(arg.value, scope)
                continue
            if name == "assert" and index == 0:
                ty = self.check_expr(arg, scope)
                self._expect(ty, ts.bool, arg.span, "assert condition", cond_msg="assert needs a Bool condition")
                continue
            if name in ("int", "float", "string", "bool") and index == 0:
                self.check_expr(arg, scope)
                continue
            self.check_expr(arg, scope)
        if name in _BUILTIN_RETURNS:
            return _BUILTIN_RETURNS[name](ts)
        return ts.unit

    def _check_method_call(self, expr: ast.MethodCall, scope: Scope) -> Ty:
        ts = self.store
        # `Option.Some(x)` / `Result.Ok(x)`: a variant constructor reached through
        # the enumeration name, which parses as a method call.
        enum_path = _as_path(expr.receiver)
        if enum_path is not None:
            enum_name = ".".join(enum_path)
            enum_info = self.enums.get(enum_name)
            if enum_info is not None and expr.method in enum_info.variants:
                ctor = ast.Call(expr.span, ast.Ident(expr.method_span, expr.method), expr.args, expr.type_args)
                return self._check_variant_ctor(expr.method, enum_name, ctor, scope)
        if isinstance(expr.receiver, (ast.Ident, ast.PathExpr)):
            root = (
                expr.receiver.name
                if isinstance(expr.receiver, ast.Ident)
                else expr.receiver.segments[0]
            )
            module_sym = scope.lookup(root) or self.globals.get(root)
            if module_sym is not None and module_sym.kind is SymbolKind.MODULE:
                module = module_sym.decl
                exported = module.exports.get(expr.method) if isinstance(module, ModuleInfo) else None
                if exported is None:
                    self.bag.error(
                        "E0242",
                        f"module `{module.name if isinstance(module, ModuleInfo) else root}` has no member `{expr.method}`",
                        expr.method_span,
                        help="Check the spelling, or read the module documentation.",
                    )
                    return ts.error
                if exported.kind is SymbolKind.FUNCTION and exported.ty is not None:
                    return self._call_value(exported.ty, _as_call(expr), scope, module_name=module.name)
                return exported.ty or ts.error
        recv_ty = self.check_expr(expr.receiver, scope)
        if recv_ty.is_error:
            for arg in expr.args:
                self.check_expr(arg, scope)
            return ts.error
        # User-defined methods on structures and enums.
        type_name = recv_ty.name if recv_ty.kind in ("nominal",) else (
            "Option" if recv_ty.kind == "optional" else ("Result" if recv_ty.kind == "result" else None)
        )
        if type_name is not None and type_name in self.methods:
            method = self.methods[type_name].get(expr.method)
            if method is not None:
                return self._call_user_method(method, recv_ty, expr, scope)
        # Interface methods are dispatched at run time on the receiver's type.
        if recv_ty.kind == "interface":
            interface = self.interfaces.get(recv_ty.name)
            declared = {m.name: m for m in interface.methods} if interface else {}
            method_decl = declared.get(expr.method)
            if method_decl is None:
                suggestion = difflib.get_close_matches(expr.method, list(declared), n=1)
                self.bag.error(
                    "E0286",
                    f"interface {recv_ty.name} has no method `{expr.method}`",
                    expr.method_span if expr.method_span != NO_SPAN else expr.span,
                    help=f"Did you mean `{suggestion[0]}`?" if suggestion else f"Check the methods available on interface {recv_ty.name}.",
                )
                for arg in expr.args:
                    self.check_expr(arg, scope)
                return ts.error
            _tps, param_tys, ret = self._signature(method_decl)
            if len(expr.args) != len(param_tys):
                self.bag.error(
                    "E0311",
                    f"`{expr.method}` takes {len(param_tys)} argument(s) but {len(expr.args)} were given",
                    expr.span,
                )
            for index, arg in enumerate(expr.args):
                found = self.check_expr(arg, scope, expected=param_tys[index] if index < len(param_tys) else None)
                if index < len(param_tys):
                    self._expect(found, param_tys[index], arg.span, f"argument {index + 1} of `{expr.method}`")
            return ret
        result = self._builtin_method(recv_ty, expr, scope)
        if result is not None:
            return result
        suggestion = difflib.get_close_matches(expr.method, self._known_methods(recv_ty), n=1)
        self.bag.error(
            "E0286",
            f"{ts.display(recv_ty.id)} has no method `{expr.method}`",
            expr.method_span if expr.method_span != NO_SPAN else expr.span,
            help=f"Did you mean `{suggestion[0]}`?" if suggestion else f"Check the methods available on {ts.display(recv_ty.id)}.",
        )
        for arg in expr.args:
            self.check_expr(arg, scope)
        return ts.error

    def _known_methods(self, ty: Ty) -> list[str]:
        names = set(_METHODS.get(ty.kind, {}) if ty.kind != "builtin" else ())
        names |= set(_NAME_METHODS.get(ty.name, {}))
        if ty.kind == "nominal":
            names |= set(self.methods.get(ty.name, {}))
        return sorted(names)

    def _call_user_method(self, method: FunctionInfo, recv_ty: Ty, expr: ast.MethodCall, scope: Scope) -> Ty:
        ts = self.store
        substitutions: dict[str, Ty] = {}
        owner = self.structs.get(method.owner or "")
        if owner is not None and recv_ty.args and len(recv_ty.args) == len(owner.type_params):
            for param, arg in zip(owner.type_params, recv_ty.args):
                substitutions[param] = ts.get(arg)
        for param in method.type_params:
            substitutions.setdefault(param, ts.fresh_var(param))
        params = [self._substitute(p, substitutions) for p in method.param_tys]
        ret = self._substitute(method.ret, substitutions)
        self._check_args(params, ret, expr, scope, method.has_defaults, method.variadic)
        for index, (param_ty, arg) in enumerate(zip(params, expr.args)):
            if isinstance(arg, ast.NamedArg):
                continue
            arg_ty = self.expr_types.get(id(arg))
            if arg_ty is not None and not self._compatible(param_ty, ts.get(arg_ty)):
                self.bag.error(
                    "E0287",
                    f"argument {index + 1} of `{expr.method}` expects {ts.display(param_ty.id)} but {ts.display(arg_ty)} was given",
                    arg.span,
                )
        if method.mutates_self:
            self._require_mutable_receiver(expr.receiver, expr.method)
        if method.decl is not None and method.decl.is_async:
            return ts.nominal("Task", [ret])
        return ret

    def _require_mutable_receiver(self, receiver: ast.Expr, method: str) -> None:
        root = receiver
        while isinstance(root, (ast.Field, ast.Index)):
            root = root.receiver
        if isinstance(root, ast.Ident):
            sym = self._lookup(root.name)
            if sym is not None and not sym.mutable:
                self.bag.error(
                    "E0288",
                    f"`{method}` modifies its receiver, but `{root.name}` is immutable",
                    receiver.span,
                    label="declared with `let`",
                    help=f"Declare it with `var {root.name} = ...` so the method may change it.",
                )

    def _substitute(self, ty: Ty, subs: dict[str, Ty]) -> Ty:
        ts = self.store
        if not subs:
            return ty
        if ty.kind == "var" and ty.name in subs:
            return subs[ty.name]
        kind = ty.kind
        if kind == "list":
            return ts.list_of(self._substitute(ts.get(ty.args[0]), subs))
        if kind == "array":
            return ts.array_of(self._substitute(ts.get(ty.args[0]), subs), ty.payload)
        if kind == "map":
            return ts.map_of(self._substitute(ts.get(ty.args[0]), subs), self._substitute(ts.get(ty.args[1]), subs))
        if kind == "set":
            return ts.set_of(self._substitute(ts.get(ty.args[0]), subs))
        if kind == "tuple":
            return ts.tuple_of([self._substitute(ts.get(a), subs) for a in ty.args])
        if kind == "optional":
            return ts.optional_of(self._substitute(ts.get(ty.args[0]), subs))
        if kind == "result":
            return ts.result_of(self._substitute(ts.get(ty.args[0]), subs), self._substitute(ts.get(ty.args[1]), subs))
        if kind == "function":
            args = [self._substitute(ts.get(a), subs) for a in ty.args]
            return ts.fn_of(args[:-1], args[-1])
        if kind == "nominal" and ty.args:
            return ts.nominal(ty.name, [self._substitute(ts.get(a), subs) for a in ty.args])
        return ty

    def _check_field(self, expr: ast.Field, scope: Scope) -> Ty:
        ts = self.store
        path = _as_path(expr.receiver)
        if path is not None:
            root = path[0]
            root_sym = scope.lookup(root) or self.globals.get(root)
            if (
                (root_sym is None or root_sym.kind is not SymbolKind.MODULE)
                and root not in self.enums
                and root not in self.structs
            ):
                self.check_expr(expr.receiver, scope)
            if root_sym is not None and root_sym.kind is SymbolKind.MODULE:
                module = root_sym.decl
                exported = module.exports.get(expr.name) if isinstance(module, ModuleInfo) else None
                if exported is None:
                    self.bag.error(
                        "E0242",
                        f"module `{module.name if isinstance(module, ModuleInfo) else root}` has no member `{expr.name}`",
                        expr.name_span,
                        help="Check the spelling, or read the module documentation.",
                    )
                    return ts.error
                if exported.kind is SymbolKind.VARIANT:
                    return self._variant_type(exported.variant_of or "", exported.name)
                return exported.ty or ts.error
            if root in self.enums and len(path) == 1:
                info = self.enums[root]
                if expr.name not in info.variants:
                    suggestion = difflib.get_close_matches(expr.name, list(info.variants), n=1)
                    self.bag.error(
                        "E0241",
                        f"enumeration `{root}` has no variant `{expr.name}`",
                        expr.name_span,
                        help=f"Did you mean `{suggestion[0]}`?" if suggestion else "Check the variant names.",
                    )
                    return ts.error
                args = [ts.fresh_var(p) for p in info.type_params]
                if root == "Option":
                    return ts.optional_of(args[0])
                if root == "Result":
                    return ts.result_of(args[0], args[1])
                return ts.nominal(root, args)
            if root in self.structs and len(path) == 1:
                self.bag.error(
                    "E0243",
                    f"`{root}` is a type and has no value member `{expr.name}`",
                    expr.name_span,
                    help="Construct a value with `Type { field: value }`.",
                )
                return ts.error
        recv = self.check_expr(expr.receiver, scope)
        if recv.is_error:
            return ts.error
        type_name = recv.name if recv.kind == "nominal" else None
        if type_name is not None and type_name in self.structs:
            struct = self.structs[type_name]
            for fname, fty, _public in struct.fields:
                if fname == expr.name:
                    subs = self._struct_substitutions(recv, struct)
                    return (self._substitute(fty, subs) if subs else fty)
            suggestion = difflib.get_close_matches(expr.name, [f[0] for f in struct.fields], n=1)
            self.bag.error(
                "E0289",
                f"structure `{type_name}` has no field `{expr.name}`",
                expr.name_span,
                help=f"Did you mean `{suggestion[0]}`?" if suggestion else f"Available fields: {', '.join(f[0] for f in struct.fields) or 'none'}.",
            )
            return ts.error
        if type_name is not None and type_name in self.enums:
            self.bag.error(
                "E0290",
                f"`{type_name}` is an enumeration; use a `match` to read its values",
                expr.name_span,
                help=f"Match the variants: {', '.join(self.enums[type_name].variants)}.",
            )
            return ts.error
        if recv.kind == "tuple":
            self.bag.error(
                "E0291",
                "tuple elements are accessed by position",
                expr.name_span,
                help="Use `tuple.0`, `tuple.1`, and so on.",
            )
            return ts.error
        if recv.kind == "optional":
            if expr.name in ("some", "value"):
                self.bag.error(
                    "E0292",
                    "an optional value must be checked before use",
                    expr.name_span,
                    help="Use `match value { Some(x) => ..., None => ... }` or `value.unwrap_or(default)`.",
                )
                return ts.error
        suggestion = difflib.get_close_matches(expr.name, self._known_methods(recv), n=1)
        self.bag.error(
            "E0293",
            f"{ts.display(recv.id)} has no field `{expr.name}`",
            expr.name_span,
            help=f"Did you mean the method `{suggestion[0]}`? Call it with `(...)`." if suggestion else "",
        )
        return ts.error

    def _check_index(self, expr: ast.Index, scope: Scope) -> Ty:
        ts = self.store
        recv = self.check_expr(expr.receiver, scope)
        index_ty = self.check_expr(expr.index, scope)
        if recv.is_error:
            return ts.error
        if recv.kind in ("list", "array"):
            self._expect(index_ty, ts.int, expr.index.span, "index", cond_msg="indices must be Int")
            return ts.get(recv.args[0])
        if recv.kind == "map":
            self._expect(index_ty, ts.get(recv.args[0]), expr.index.span, "map key")
            return ts.get(recv.args[1])
        if recv.id == ts.string.id:
            self._expect(index_ty, ts.int, expr.index.span, "index", cond_msg="string indices must be Int")
            return ts.char
        if recv.kind == "tuple":
            if isinstance(expr.index, ast.IntLit):
                position = expr.index.value
                if 0 <= position < len(recv.args):
                    return ts.get(recv.args[position])
                self.bag.error(
                    "E0294",
                    f"this tuple has {len(recv.args)} element(s), so index {position} is out of range",
                    expr.index.span,
                )
                return ts.error
            self.bag.error(
                "E0295",
                "tuple elements are accessed with a number literal",
                expr.index.span,
                help="Write `pair.0` and `pair.1`.",
            )
            return ts.error
        self.bag.error(
            "E0296",
            f"{ts.display(recv.id)} cannot be indexed",
            expr.span,
            help="Indexing works on lists, arrays, maps, strings and tuples.",
        )
        return ts.error

    def _check_struct_lit(self, expr: ast.StructLit, scope: Scope) -> Ty:
        ts = self.store
        name = ".".join(expr.path)
        struct = self.structs.get(name)
        if struct is None and len(expr.path) == 2:
            root = scope.lookup(expr.path[0]) or self.globals.get(expr.path[0])
            if root is not None and root.kind is SymbolKind.MODULE and isinstance(root.decl, ModuleInfo):
                struct = self.structs.get(f"{root.decl.name}.{expr.path[1]}")
                # Keep the unqualified name: it is the one the type system uses.
                name = expr.path[1]
        if struct is None:
            if name in self.enums:
                self.bag.error(
                    "E0297",
                    f"`{name}` is an enumeration and cannot be built like a structure",
                    expr.path_span,
                    help=f"Use one of its variants: {', '.join(self.enums[name].variants)}.",
                )
            else:
                suggestion = difflib.get_close_matches(name, list(self.structs), n=1)
                self.bag.error(
                    "E0298",
                    f"cannot find structure `{name}`",
                    expr.path_span,
                    help=f"Did you mean `{suggestion[0]}`?" if suggestion else "Declare the structure first.",
                )
            for init in expr.fields:
                self.check_expr(init.value, scope)
            return ts.error
        type_args = [self._resolve_type(t, {}) for t in expr.type_args] if expr.type_args else [
            ts.fresh_var(p) for p in struct.type_params
        ]
        substitutions: dict[str, Ty] = {}
        for param, arg in zip(struct.type_params, type_args):
            substitutions[param] = arg
        provided: dict[str, ast.FieldInit] = {}
        for init in expr.fields:
            if init.name in provided:
                self.bag.error(
                    "E0299",
                    f"field `{init.name}` is set more than once",
                    init.name_span,
                    help="Each field may appear once in a structure literal.",
                )
            provided[init.name] = init
        declared = {fname: (self._substitute(fty, substitutions), public) for fname, fty, public in struct.fields}
        for fname, init in provided.items():
            if fname not in declared:
                suggestion = difflib.get_close_matches(fname, list(declared), n=1)
                self.bag.error(
                    "E0300",
                    f"structure `{name}` has no field `{fname}`",
                    init.name_span,
                    help=f"Did you mean `{suggestion[0]}`?" if suggestion else f"Fields are: {', '.join(declared) or 'none'}.",
                )
                self.check_expr(init.value, scope)
                continue
            expected = declared[fname][0]
            value_ty = self.check_expr(init.value, scope, expected=expected)
            if not self._compatible(expected, value_ty):
                self.bag.error(
                    "E0301",
                    f"field `{fname}` expects {ts.display(expected.id)} but {ts.display(value_ty.id)} was given",
                    init.value.span,
                )
        missing = [fname for fname in declared if fname not in provided]
        if missing:
            self.bag.error(
                "E0302",
                f"structure `{name}` is missing the field(s) {', '.join(missing)}",
                expr.span,
                help="Every field must be given a value when a structure is created.",
            )
        return ts.nominal(name, type_args)

    def _check_cast(self, expr: ast.Cast, scope: Scope) -> Ty:
        ts = self.store
        source = self.check_expr(expr.value, scope)
        target = self._resolve_type(expr.target, {})
        if source.is_error or target.is_error:
            return target
        numeric = source.is_numeric and target.is_numeric
        allowed = (
            numeric
            or (source.is_integer and target.id == ts.char.id)
            or (source.id == ts.char.id and target.is_integer)
            or target.id == ts.string.id
            or source.id == ts.string.id
        )
        if not allowed:
            self.bag.error(
                "E0303",
                f"cannot convert {ts.display(source.id)} to {ts.display(target.id)} with `as`",
                expr.span,
                help="`as` converts between numbers, between `Char` and integers, and to or from `String`.",
            )
            return target
        return target

    def _check_try(self, expr: ast.TryPropagate, scope: Scope) -> Ty:
        ts = self.store
        inner = self.check_expr(expr.value, scope)
        if inner.is_error:
            return ts.error
        if inner.kind == "optional":
            if self.return_ty.kind != "optional":
                self.bag.error(
                    "E0304",
                    "`?` on an optional value needs a function that returns an optional",
                    expr.span,
                    help=f"This function returns {ts.display(self.return_ty.id)}. Use `match` or `.unwrap_or(..)` instead.",
                )
            return ts.get(inner.args[0])
        if inner.kind == "result":
            if self.return_ty.kind != "result":
                self.bag.error(
                    "E0305",
                    "`?` on a Result needs a function that returns a Result",
                    expr.span,
                    help=f"This function returns {ts.display(self.return_ty.id)}. Handle the error with `match` instead.",
                )
            elif self.return_ty.args[1] != inner.args[1]:
                self.bag.error(
                    "E0306",
                    "the error type does not match the function's Result error type",
                    expr.span,
                    help=f"Convert the error, or change the function to return Result<_, {ts.display(ts.get(inner.args[1]).id)}>.",
                )
            return ts.get(inner.args[0])
        self.bag.error(
            "E0307",
            "`?` can only be used on `Result` or `Option` values",
            expr.span,
            help=f"This value has type {ts.display(inner.id)}.",
        )
        return ts.error

    # ==================================================================
    # Builtin methods
    # ==================================================================
    def _builtin_method(self, recv: Ty, expr: ast.MethodCall, scope: Scope) -> Ty | None:
        ts = self.store
        name = expr.method
        kind = recv.kind
        if kind == "builtin":
            table = _NAME_METHODS.get(recv.name)
        else:
            table = _METHODS.get(kind) or _NAME_METHODS.get(recv.name)
        if table is None:
            return None
        spec = table.get(name)
        if spec is None:
            return None
        if name in _MUTATING_METHODS:
            self._require_mutable_receiver(expr.receiver, name)
        elem = ts.get(recv.args[0]) if recv.args else ts.any
        args: list[Ty] = []
        callbacks = {"map", "filter", "for_each", "any", "all", "find", "position", "count", "sorted_by", "flat_map"}
        predicates = {"filter", "any", "all", "find", "position", "count"}
        for index, arg in enumerate(expr.args):
            if name in callbacks and index == 0 and not isinstance(arg, ast.NamedArg):
                result = ts.bool if name in predicates else ts.fresh_var("U")
                expected_fn = ts.fn_of([elem], result)
                args.append(self.check_expr(arg, scope, expected=expected_fn))
            else:
                args.append(self.check_expr(arg, scope))
        try:
            result = spec(self, recv, elem, args, expr)
        except _Abort:
            return ts.error
        return result

    # ==================================================================
    # Helpers
    # ==================================================================
    def _lookup(self, name: str) -> Symbol | None:
        for scope in reversed(self.scope_stack):
            sym = scope.lookup_local(name)
            if sym is not None:
                return sym
        return self.globals.get(name)

    def _iter_element(self, ty: Ty, span: Span) -> Ty:
        ts = self.store
        if ty.is_error:
            return ts.error
        if ty.kind == "nominal" and ty.name == "IntegerRange":
            return ts.int
        if ty.kind in ("list", "array"):
            return ts.get(ty.args[0])
        if ty.kind == "set":
            return ts.get(ty.args[0])
        if ty.kind == "map":
            return ts.tuple_of([ts.get(ty.args[0]), ts.get(ty.args[1])])
        if ty.id == ts.string.id:
            return ts.char
        if ty.kind == "optional":
            self.bag.error(
                "E0308",
                "an optional value cannot be iterated directly",
                span,
                help="Use `if let`-style `match`, or `value.unwrap_or(..)`.",
            )
            return ts.error
        self.bag.error(
            "E0309",
            f"{ts.display(ty.id)} cannot be used in a `for` loop",
            span,
            help="Loops work on ranges (`1..10`), lists, sets, maps and strings.",
        )
        return ts.error

    def _resolve_var(self, ty: Ty) -> Ty:
        """Resolve a type variable with `Any`-like semantics.

        In FAS+ generic parameters without bounds accept any type; an
        unconstrained variable therefore behaves like the top type.
        """
        if ty.kind == "var":
            return self.store.any
        return ty

    def _compatible(self, expected: Ty, found: Ty) -> bool:
        ts = self.store
        if expected.is_error or found.is_error:
            return True
        if expected.id == ts.any.id:
            return self._is_type(found)
        if expected.is_never or found.is_never:
            return True
        if expected.id == found.id:
            return True
        if expected.kind == "var" or found.kind == "var":
            return True
        if expected.kind == "builtin" and found.kind == "builtin":
            return self._numeric_widening(expected, found)
        if expected.kind in ("list", "array") and found.kind in ("list", "array"):
            return self._compatible(ts.get(expected.args[0]), ts.get(found.args[0]))
        if expected.kind == "optional" and found.kind == "optional":
            return self._compatible(ts.get(expected.args[0]), ts.get(found.args[0]))
        if expected.kind == "result" and found.kind == "result":
            return self._compatible(ts.get(expected.args[0]), ts.get(found.args[0])) and self._compatible(
                ts.get(expected.args[1]), ts.get(found.args[1])
            )
        if expected.kind == "map" and found.kind == "map":
            return self._compatible(ts.get(expected.args[0]), ts.get(found.args[0])) and self._compatible(
                ts.get(expected.args[1]), ts.get(found.args[1])
            )
        if expected.kind == "set" and found.kind == "set":
            return self._compatible(ts.get(expected.args[0]), ts.get(found.args[0]))
        if expected.kind == "tuple" and found.kind == "tuple" and len(expected.args) == len(found.args):
            return all(self._compatible(ts.get(a), ts.get(b)) for a, b in zip(expected.args, found.args))
        if expected.kind == "function" and found.kind == "function" and len(expected.args) == len(found.args):
            return all(self._compatible(ts.get(a), ts.get(b)) for a, b in zip(expected.args, found.args))
        if expected.kind == "nominal" and found.kind == "nominal":
            if expected.name == "Task" or found.name == "Task":
                return True
            if expected.name == found.name and len(expected.args) == len(found.args):
                return all(self._compatible(ts.get(a), ts.get(b)) for a, b in zip(expected.args, found.args))
            # `Task<T>` is compatible with a Task of any T when awaiting.
            return False
        if expected.kind == "self" and found.kind == "nominal":
            return expected.args and ts.get(expected.args[0]).id == found.id
        if expected.kind == "interface" or found.kind == "interface":
            return True
        return False

    def _numeric_widening(self, expected: Ty, found: Ty) -> bool:
        # Widening is allowed only in the safe direction (no data loss).
        widths = {"Int8": 8, "Int16": 16, "Int32": 32, "Int64": 64, "Int": 64,
                  "UInt8": 8, "UInt16": 16, "UInt32": 32, "UInt64": 64}
        if expected.name in widths and found.name in widths:
            return widths[found.name] <= widths[expected.name] and expected.name[0] == found.name[0]
        if expected.name in FLOAT_TYPES and found.name in FLOAT_TYPES:
            return FLOAT_TYPES and (expected.name == "Float" or found.name == "Float32")
        return False

    def _is_type(self, ty: Ty) -> bool:
        return not ty.is_error

    def _expect(self, found: Ty, expected: Ty, span: Span, context: str, cond_msg: str | None = None) -> None:
        found = self._resolve_var(found)
        expected = self._resolve_var(expected)
        if found.is_error or expected.is_error:
            return
        if self._compatible(expected, found):
            return
        ts = self.store
        message = f"{context} must be {ts.display(expected.id)} but this is {ts.display(found.id)}"
        if cond_msg and expected.id == ts.bool.id:
            message = cond_msg
        self.bag.error("E0310", message, span, help=self._mismatch_help(expected, found))

    def _is_hashable(self, ty: Ty) -> bool:
        ts = self.store
        resolved = self._resolve_var(ty)
        if resolved.is_error or resolved.kind == "var":
            return True
        if resolved.kind == "builtin":
            return resolved.name in ("Int", "Float", "String", "Char", "Bool", "Int8", "Int16", "Int32", "Int64",
                                     "UInt8", "UInt16", "UInt32", "UInt64", "Float32", "Float64")
        if resolved.kind == "nominal":
            return resolved.name in self.enums
        return resolved.kind in ("optional",) and self._is_hashable(ts.get(resolved.args[0]))

    def _is_copy(self, ty: Ty) -> bool:
        ts = self.store
        if ty.is_error:
            return True
        if ty.kind in ("builtin", "var", "function", "interface", "optional", "result", "tuple", "list", "map", "set", "array"):
            if ty.kind == "list" or ty.kind == "map" or ty.kind == "set":
                return False
            if ty.kind == "array":
                return self._is_copy(ts.get(ty.args[0]))
            if ty.kind in ("optional", "result", "tuple"):
                return all(self._is_copy(ts.get(a)) for a in ty.args)
            return True
        if ty.kind == "nominal":
            struct = self.structs.get(ty.name)
            if struct is not None:
                return all(self._is_copy(fty) for _n, fty, _p in struct.fields)
            return True
        return True


# --------------------------------------------------------------------------
# Builtin method table
# --------------------------------------------------------------------------
def _method(name: str, *specs):
    return name


def _nargs(expr: ast.MethodCall, low: int, high: int, who: str, bag: DiagnosticBag) -> bool:
    count = len(expr.args)
    if low <= count <= high:
        return True
    bag.error(
        "E0311",
        f"`{who}` takes {low if low == high else f'{low} to {high}'} argument(s) but {count} were given",
        expr.span,
    )
    return False


def _string_methods() -> dict:
    ts_any = None
    methods: dict[str, object] = {}

    def register(name):
        def wrapper(fn):
            methods[name] = fn
            return fn

        return wrapper

    @register("len")
    def _len(a, recv, elem, args, expr):
        a.bag  # noqa: B018 - keep analyzer reference explicit
        return a.store.int

    @register("is_empty")
    def _is_empty(a, recv, elem, args, expr):
        return a.store.bool

    @register("to_upper")
    def _to_upper(a, recv, elem, args, expr):
        return a.store.string

    @register("to_lower")
    def _to_lower(a, recv, elem, args, expr):
        return a.store.string

    @register("trim")
    def _trim(a, recv, elem, args, expr):
        return a.store.string

    @register("trim_start")
    def _trim_start(a, recv, elem, args, expr):
        return a.store.string

    @register("trim_end")
    def _trim_end(a, recv, elem, args, expr):
        return a.store.string

    @register("split")
    def _split(a, recv, elem, args, expr):
        _nargs(expr, 1, 1, "split", a.bag)
        return a.store.list_of(a.store.string)

    @register("lines")
    def _lines(a, recv, elem, args, expr):
        return a.store.list_of(a.store.string)

    @register("words")
    def _words(a, recv, elem, args, expr):
        return a.store.list_of(a.store.string)

    @register("chars")
    def _chars(a, recv, elem, args, expr):
        return a.store.list_of(a.store.char)

    @register("bytes")
    def _bytes(a, recv, elem, args, expr):
        return a.store.list_of(a.store.uint8)

    @register("contains")
    def _contains(a, recv, elem, args, expr):
        _nargs(expr, 1, 1, "contains", a.bag)
        return a.store.bool

    @register("starts_with")
    def _starts_with(a, recv, elem, args, expr):
        _nargs(expr, 1, 1, "starts_with", a.bag)
        return a.store.bool

    @register("ends_with")
    def _ends_with(a, recv, elem, args, expr):
        _nargs(expr, 1, 1, "ends_with", a.bag)
        return a.store.bool

    @register("replace")
    def _replace(a, recv, elem, args, expr):
        _nargs(expr, 2, 2, "replace", a.bag)
        return a.store.string

    @register("substring")
    def _substring(a, recv, elem, args, expr):
        _nargs(expr, 1, 2, "substring", a.bag)
        return a.store.string

    @register("index_of")
    def _index_of(a, recv, elem, args, expr):
        _nargs(expr, 1, 1, "index_of", a.bag)
        return a.store.optional_of(a.store.int)

    @register("repeat")
    def _repeat(a, recv, elem, args, expr):
        _nargs(expr, 1, 1, "repeat", a.bag)
        return a.store.string

    @register("parse_int")
    def _parse_int(a, recv, elem, args, expr):
        return a.store.result_of(a.store.int, a.store.string)

    @register("parse_float")
    def _parse_float(a, recv, elem, args, expr):
        return a.store.result_of(a.store.float, a.store.string)

    @register("reverse")
    def _reverse(a, recv, elem, args, expr):
        return a.store.string

    @register("pad_start")
    def _pad_start(a, recv, elem, args, expr):
        _nargs(expr, 2, 2, "pad_start", a.bag)
        return a.store.string

    @register("pad_end")
    def _pad_end(a, recv, elem, args, expr):
        _nargs(expr, 2, 2, "pad_end", a.bag)
        return a.store.string

    @register("to_string")
    def _to_string(a, recv, elem, args, expr):
        return a.store.string

    @register("byte_at")
    def _byte_at(a, recv, elem, args, expr):
        _nargs(expr, 1, 1, "byte_at", a.bag)
        return a.store.int

    @register("clone")
    def _clone(a, recv, elem, args, expr):
        return recv

    return methods


def _list_methods() -> dict:
    methods: dict[str, object] = {}

    def register(name):
        def wrapper(fn):
            methods[name] = fn
            return fn

        return wrapper

    @register("len")
    def _len(a, recv, elem, args, expr):
        return a.store.int

    @register("is_empty")
    def _is_empty(a, recv, elem, args, expr):
        return a.store.bool

    @register("push")
    def _push(a, recv, elem, args, expr):
        _nargs(expr, 1, 1, "push", a.bag)
        if args and not a._compatible(elem, args[0]):
            a.bag.error(
                "E0312",
                f"`push` expects {a.store.display(elem.id)} but {a.store.display(args[0].id)} was given",
                expr.args[0].span,
            )
        return a.store.unit

    @register("remove_at")
    def _remove_at(sema, recv, elem, args, expr):
        _nargs(expr, 1, 1, "remove_at", sema.bag)
        return elem

    @register("pop")
    def _pop(a, recv, elem, args, expr):
        return a.store.optional_of(elem)

    @register("get")
    def _get(a, recv, elem, args, expr):
        _nargs(expr, 1, 1, "get", a.bag)
        if args and args[0].id != a.store.int.id:
            a.bag.error("E0313", "`get` expects an Int index", expr.args[0].span)
        return a.store.optional_of(elem)

    @register("set")
    def _set(a, recv, elem, args, expr):
        _nargs(expr, 2, 2, "set", a.bag)
        if args and args[0].id != a.store.int.id:
            a.bag.error("E0314", "`set` expects an Int index", expr.args[0].span)
        return a.store.unit

    @register("push_all")
    def _push_all(a, recv, elem, args, expr):
        _nargs(expr, 1, 1, "push_all", a.bag)
        return a.store.unit

    @register("contains")
    def _contains(a, recv, elem, args, expr):
        _nargs(expr, 1, 1, "contains", a.bag)
        return a.store.bool

    @register("index_of")
    def _index_of(a, recv, elem, args, expr):
        _nargs(expr, 1, 1, "index_of", a.bag)
        return a.store.optional_of(a.store.int)

    @register("first")
    def _first(a, recv, elem, args, expr):
        return a.store.optional_of(elem)

    @register("last")
    def _last(a, recv, elem, args, expr):
        return a.store.optional_of(elem)

    @register("reverse")
    def _reverse(a, recv, elem, args, expr):
        return a.store.list_of(elem)

    @register("sorted")
    def _sorted(a, recv, elem, args, expr):
        return a.store.list_of(elem)

    @register("sorted_by")
    def _sorted_by(a, recv, elem, args, expr):
        _nargs(expr, 1, 1, "sorted_by", a.bag)
        return a.store.list_of(elem)

    @register("join")
    def _join(a, recv, elem, args, expr):
        _nargs(expr, 1, 1, "join", a.bag)
        return a.store.string

    @register("slice")
    def _slice(a, recv, elem, args, expr):
        _nargs(expr, 2, 2, "slice", a.bag)
        return a.store.list_of(elem)

    @register("take")
    def _take(a, recv, elem, args, expr):
        _nargs(expr, 1, 1, "take", a.bag)
        return a.store.list_of(elem)

    @register("skip")
    def _skip(a, recv, elem, args, expr):
        _nargs(expr, 1, 1, "skip", a.bag)
        return a.store.list_of(elem)

    @register("sum")
    def _sum(a, recv, elem, args, expr):
        if not elem.is_numeric:
            a.bag.error("E0315", "`sum` needs a list of numbers", expr.span)
        return elem

    @register("product")
    def _product(a, recv, elem, args, expr):
        return elem

    @register("min")
    def _min(a, recv, elem, args, expr):
        return a.store.optional_of(elem)

    @register("max")
    def _max(a, recv, elem, args, expr):
        return a.store.optional_of(elem)

    @register("any")
    def _any(a, recv, elem, args, expr):
        _check_predicate(a, elem, expr, "any")
        return a.store.bool

    @register("all")
    def _all(a, recv, elem, args, expr):
        _check_predicate(a, elem, expr, "all")
        return a.store.bool

    @register("find")
    def _find(a, recv, elem, args, expr):
        _check_predicate(a, elem, expr, "find")
        return a.store.optional_of(elem)

    @register("position")
    def _position(a, recv, elem, args, expr):
        _check_predicate(a, elem, expr, "position")
        return a.store.optional_of(a.store.int)

    @register("count")
    def _count(a, recv, elem, args, expr):
        _check_predicate(a, elem, expr, "count")
        return a.store.int

    @register("map")
    def _map(a, recv, elem, args, expr):
        _nargs(expr, 1, 1, "map", a.bag)
        if not args:
            return a.store.list_of(a.store.fresh_var("U"))
        fn_ty = args[0]
        if fn_ty.kind == "function" and fn_ty.args:
            return a.store.list_of(a.store.get(fn_ty.args[-1]))
        return a.store.list_of(a.store.fresh_var("U"))

    @register("filter")
    def _filter(a, recv, elem, args, expr):
        _check_predicate(a, elem, expr, "filter")
        return a.store.list_of(elem)

    @register("for_each")
    def _for_each(a, recv, elem, args, expr):
        _nargs(expr, 1, 1, "for_each", a.bag)
        return a.store.unit

    @register("reduce")
    def _reduce(a, recv, elem, args, expr):
        _nargs(expr, 2, 2, "reduce", a.bag)
        if args:
            return args[0]
        return a.store.fresh_var("U")

    @register("flat_map")
    def _flat_map(a, recv, elem, args, expr):
        _nargs(expr, 1, 1, "flat_map", a.bag)
        if args and args[0].kind == "function" and args[0].args:
            inner = a.store.get(args[0].args[-1])
            if inner.kind == "list":
                return inner
        return a.store.list_of(a.store.fresh_var("U"))

    @register("enumerate")
    def _enumerate(a, recv, elem, args, expr):
        return a.store.list_of(a.store.tuple_of([a.store.int, elem]))

    @register("zip")
    def _zip(a, recv, elem, args, expr):
        _nargs(expr, 1, 1, "zip", a.bag)
        other = args[0] if args else a.store.list_of(a.store.fresh_var("U"))
        other_elem = a.store.get(other.args[0]) if other.kind in ("list", "array") else a.store.fresh_var("U")
        return a.store.list_of(a.store.tuple_of([elem, other_elem]))

    @register("chunks")
    def _chunks(a, recv, elem, args, expr):
        _nargs(expr, 1, 1, "chunks", a.bag)
        return a.store.list_of(a.store.list_of(elem))

    @register("distinct")
    def _distinct(a, recv, elem, args, expr):
        return a.store.list_of(elem)

    @register("flatten")
    def _flatten(a, recv, elem, args, expr):
        if elem.kind == "list":
            return elem
        return a.store.list_of(elem)

    @register("clone")
    def _clone(a, recv, elem, args, expr):
        return recv

    @register("to_set")
    def _to_set(a, recv, elem, args, expr):
        return a.store.set_of(elem)

    @register("clear")
    def _clear(a, recv, elem, args, expr):
        return a.store.unit

    @register("extend")
    def _extend(a, recv, elem, args, expr):
        _nargs(expr, 1, 1, "extend", a.bag)
        return a.store.unit

    return methods


def _check_predicate(a: "SemanticAnalyzer", elem: Ty, expr: ast.MethodCall, who: str) -> None:
    _nargs(expr, 1, 1, who, a.bag)
    if not expr.args:
        return
    arg = a.expr_types.get(id(expr.args[0]))
    if arg is None:
        return
    ty = a.store.get(arg)
    if ty.kind != "function":
        a.bag.error(
            "E0316",
            f"`{who}` needs a function, but this is {a.store.display(ty.id)}",
            expr.args[0].span,
            help="Write a closure such as `x => x > 0`.",
        )
        return
    if ty.args and ty.args[-1] != a.store.bool.id:
        a.bag.error(
            "E0317",
            f"the function passed to `{who}` must return Bool",
            expr.args[0].span,
        )


def _map_methods() -> dict:
    methods: dict[str, object] = {}

    def register(name):
        def wrapper(fn):
            methods[name] = fn
            return fn

        return wrapper

    @register("len")
    def _len(a, recv, elem, args, expr):
        return a.store.int

    @register("is_empty")
    def _is_empty(a, recv, elem, args, expr):
        return a.store.bool

    @register("set")
    def _set(a, recv, elem, args, expr):
        _nargs(expr, 2, 2, "set", a.bag)
        return a.store.unit

    @register("get")
    def _get(a, recv, elem, args, expr):
        _nargs(expr, 1, 1, "get", a.bag)
        return a.store.optional_of(a.store.get(recv.args[1]))

    @register("remove")
    def _remove(a, recv, elem, args, expr):
        _nargs(expr, 1, 1, "remove", a.bag)
        return a.store.optional_of(a.store.get(recv.args[1]))

    @register("contains_key")
    def _contains_key(a, recv, elem, args, expr):
        _nargs(expr, 1, 1, "contains_key", a.bag)
        return a.store.bool

    @register("keys")
    def _keys(a, recv, elem, args, expr):
        return a.store.list_of(a.store.get(recv.args[0]))

    @register("values")
    def _values(a, recv, elem, args, expr):
        return a.store.list_of(a.store.get(recv.args[1]))

    @register("entries")
    def _entries(a, recv, elem, args, expr):
        return a.store.list_of(a.store.tuple_of([a.store.get(recv.args[0]), a.store.get(recv.args[1])]))

    @register("clone")
    def _clone(a, recv, elem, args, expr):
        return recv

    @register("clear")
    def _clear(a, recv, elem, args, expr):
        return a.store.unit

    return methods


def _set_methods() -> dict:
    methods: dict[str, object] = {}

    def register(name):
        def wrapper(fn):
            methods[name] = fn
            return fn

        return wrapper

    @register("len")
    def _len(a, recv, elem, args, expr):
        return a.store.int

    @register("is_empty")
    def _is_empty(a, recv, elem, args, expr):
        return a.store.bool

    @register("add")
    def _add(a, recv, elem, args, expr):
        _nargs(expr, 1, 1, "add", a.bag)
        return a.store.unit

    @register("remove")
    def _remove(a, recv, elem, args, expr):
        _nargs(expr, 1, 1, "remove", a.bag)
        return a.store.bool

    @register("contains")
    def _contains(a, recv, elem, args, expr):
        _nargs(expr, 1, 1, "contains", a.bag)
        return a.store.bool

    @register("to_list")
    def _to_list(a, recv, elem, args, expr):
        return a.store.list_of(elem)

    @register("union")
    def _union(a, recv, elem, args, expr):
        return recv

    @register("intersect")
    def _intersect(a, recv, elem, args, expr):
        return recv

    @register("difference")
    def _difference(a, recv, elem, args, expr):
        return recv

    @register("byte_at")
    def _byte_at(a, recv, elem, args, expr):
        _nargs(expr, 1, 1, "byte_at", a.bag)
        return a.store.int

    @register("clone")
    def _clone(a, recv, elem, args, expr):
        return recv

    return methods


def _numeric_methods() -> dict:
    methods: dict[str, object] = {}

    def register(name):
        def wrapper(fn):
            methods[name] = fn
            return fn

        return wrapper

    @register("abs")
    def _abs(a, recv, elem, args, expr):
        return recv

    @register("min")
    def _min(a, recv, elem, args, expr):
        _nargs(expr, 1, 1, "min", a.bag)
        return recv

    @register("max")
    def _max(a, recv, elem, args, expr):
        _nargs(expr, 1, 1, "max", a.bag)
        return recv

    @register("clamp")
    def _clamp(a, recv, elem, args, expr):
        _nargs(expr, 2, 2, "clamp", a.bag)
        return recv

    @register("to_string")
    def _to_string(a, recv, elem, args, expr):
        return a.store.string

    @register("is_nan")
    def _is_nan(a, recv, elem, args, expr):
        return a.store.bool

    @register("is_infinite")
    def _is_infinite(a, recv, elem, args, expr):
        return a.store.bool

    @register("floor")
    def _floor(a, recv, elem, args, expr):
        return recv

    @register("ceil")
    def _ceil(a, recv, elem, args, expr):
        return recv

    @register("round")
    def _round(a, recv, elem, args, expr):
        return recv

    @register("round_to")
    def _round_to(a, recv, elem, args, expr):
        _nargs(expr, 1, 1, "round_to", a.bag)
        return recv

    @register("sqrt")
    def _sqrt(a, recv, elem, args, expr):
        return recv

    @register("pow")
    def _pow(a, recv, elem, args, expr):
        _nargs(expr, 1, 1, "pow", a.bag)
        return recv

    @register("to_int")
    def _to_int(a, recv, elem, args, expr):
        return a.store.int

    @register("to_float")
    def _to_float(a, recv, elem, args, expr):
        return a.store.float

    @register("signum")
    def _signum(a, recv, elem, args, expr):
        return recv

    @register("byte_at")
    def _byte_at(a, recv, elem, args, expr):
        _nargs(expr, 1, 1, "byte_at", a.bag)
        return a.store.int

    @register("clone")
    def _clone(a, recv, elem, args, expr):
        return recv

    return methods


def _optional_methods() -> dict:
    methods: dict[str, object] = {}

    def register(name):
        def wrapper(fn):
            methods[name] = fn
            return fn

        return wrapper

    @register("is_some")
    def _is_some(a, recv, elem, args, expr):
        return a.store.bool

    @register("is_none")
    def _is_none(a, recv, elem, args, expr):
        return a.store.bool

    @register("unwrap")
    def _unwrap(a, recv, elem, args, expr):
        return elem

    @register("unwrap_or")
    def _unwrap_or(a, recv, elem, args, expr):
        _nargs(expr, 1, 1, "unwrap_or", a.bag)
        return elem

    @register("expect")
    def _expect(a, recv, elem, args, expr):
        _nargs(expr, 1, 1, "expect", a.bag)
        return elem

    @register("map")
    def _map(a, recv, elem, args, expr):
        _nargs(expr, 1, 1, "map", a.bag)
        if expr.args:
            ty = a.expr_types.get(id(expr.args[0]))
            if ty is not None:
                fn_ty = a.store.get(ty)
                if fn_ty.kind == "function" and fn_ty.args:
                    return a.store.optional_of(a.store.get(fn_ty.args[-1]))
        return a.store.optional_of(a.store.fresh_var("U"))

    return methods


def _result_methods() -> dict:
    methods: dict[str, object] = {}

    def register(name):
        def wrapper(fn):
            methods[name] = fn
            return fn

        return wrapper

    @register("is_ok")
    def _is_ok(a, recv, elem, args, expr):
        return a.store.bool

    @register("is_err")
    def _is_err(a, recv, elem, args, expr):
        return a.store.bool

    @register("unwrap")
    def _unwrap(a, recv, elem, args, expr):
        return a.store.get(recv.args[0])

    @register("unwrap_or")
    def _unwrap_or(a, recv, elem, args, expr):
        _nargs(expr, 1, 1, "unwrap_or", a.bag)
        return a.store.get(recv.args[0])

    @register("unwrap_or_else")
    def _unwrap_or_else(a, recv, elem, args, expr):
        _nargs(expr, 1, 1, "unwrap_or_else", a.bag)
        return a.store.get(recv.args[0])

    @register("error")
    def _error(a, recv, elem, args, expr):
        return a.store.optional_of(a.store.get(recv.args[1]))

    @register("ok")
    def _ok(a, recv, elem, args, expr):
        return a.store.optional_of(a.store.get(recv.args[0]))

    @register("map")
    def _map(a, recv, elem, args, expr):
        _nargs(expr, 1, 1, "map", a.bag)
        if expr.args:
            ty = a.expr_types.get(id(expr.args[0]))
            if ty is not None:
                fn_ty = a.store.get(ty)
                if fn_ty.kind == "function" and fn_ty.args:
                    return a.store.result_of(a.store.get(fn_ty.args[-1]), a.store.get(recv.args[1]))
        return a.store.result_of(a.store.fresh_var("U"), a.store.get(recv.args[1]))

    @register("map_error")
    def _map_error(a, recv, elem, args, expr):
        _nargs(expr, 1, 1, "map_error", a.bag)
        return recv

    @register("expect")
    def _expect(a, recv, elem, args, expr):
        _nargs(expr, 1, 1, "expect", a.bag)
        return a.store.get(recv.args[0])

    return methods


def _char_methods() -> dict:
    methods: dict[str, object] = {}

    def register(name):
        def wrapper(fn):
            methods[name] = fn
            return fn

        return wrapper

    for name in ("is_digit", "is_alpha", "is_alphanumeric", "is_whitespace", "is_upper", "is_lower"):
        methods[name] = lambda a, recv, elem, args, expr: a.store.bool
    for name in ("to_upper", "to_lower", "to_string"):
        methods[name] = lambda a, recv, elem, args, expr: (
            a.store.char if name != "to_string" else a.store.string
        )
    methods["code"] = lambda a, recv, elem, args, expr: a.store.int
    return methods


_METHODS: dict[str, dict] = {
    "string": _string_methods(),
    "builtin": {},
    "list": _list_methods(),
    "array": _list_methods(),
    "map": _map_methods(),
    "set": _set_methods(),
    "optional": _optional_methods(),
    "result": _result_methods(),
}
_INT_METHODS = _numeric_methods()
_FLOAT_METHODS = _numeric_methods()
_METHODS["char"] = _char_methods()
# Numeric primitive methods are keyed by type name, resolved below in
# `_builtin_method` via the nominal fallback table.
_NAME_METHODS = {
    "Int": _INT_METHODS, "Int8": _INT_METHODS, "Int16": _INT_METHODS, "Int32": _INT_METHODS, "Int64": _INT_METHODS,
    "UInt8": _INT_METHODS, "UInt16": _INT_METHODS, "UInt32": _INT_METHODS, "UInt64": _INT_METHODS,
    "Float": _FLOAT_METHODS, "Float32": _FLOAT_METHODS, "Float64": _FLOAT_METHODS,
    "Char": _METHODS["char"],
    "String": _METHODS["string"],
    # `Any` is the type of dynamically typed values (JSON, FFI). Reflection-ish
    # queries are allowed on it; the VM dispatches on the runtime type.
    "Any": {
        "is_number": lambda sema, recv, elem, args, expr: sema.store.bool,
        "is_string": lambda sema, recv, elem, args, expr: sema.store.bool,
        "is_integer": lambda sema, recv, elem, args, expr: sema.store.bool,
        "is_float": lambda sema, recv, elem, args, expr: sema.store.bool,
        "is_list": lambda sema, recv, elem, args, expr: sema.store.bool,
        "is_map": lambda sema, recv, elem, args, expr: sema.store.bool,
        "is_bool": lambda sema, recv, elem, args, expr: sema.store.bool,
        "is_unit": lambda sema, recv, elem, args, expr: sema.store.bool,
        "to_string": lambda sema, recv, elem, args, expr: sema.store.string,
        "to_int": lambda sema, recv, elem, args, expr: sema.store.int,
        "to_float": lambda sema, recv, elem, args, expr: sema.store.float,
        "keys": lambda sema, recv, elem, args, expr: sema.store.list_of(sema.store.string),
        "len": lambda sema, recv, elem, args, expr: sema.store.int,
        "clone": lambda sema, recv, elem, args, expr: sema.store.any,
    },
}


def _iter_all_statements(node):
    """Yield every statement in a tree (used for mutation analysis)."""
    from .ast import iter_stmt_exprs, walk_expr

    stack = [node]
    while stack:
        current = stack.pop()
        if isinstance(current, ast.Block):
            for stmt in current.statements:
                yield stmt
                stack.append(stmt)
        elif isinstance(current, ast.Stmt):
            for expr in iter_stmt_exprs(current):
                stack.append(expr)
        elif isinstance(current, ast.Expr):
            for child in walk_expr(current):
                if isinstance(child, ast.Block):
                    stack.append(child)


def _suffix_type(suffix: str) -> str:
    mapping = {
        "i8": "Int8", "i16": "Int16", "i32": "Int32", "i64": "Int64",
        "u8": "UInt8", "u16": "UInt16", "u32": "UInt32", "u64": "UInt64",
        "f": "Float", "f32": "Float32", "f64": "Float64",
    }
    return mapping.get(suffix, "Int")
