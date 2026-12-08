"""FAS+ bytecode compiler: typed AST -> bytecode.

The compiler walks the type-checked AST and emits instructions for the FAS+ VM.
It performs a few deliberate optimisations:

* integer constants are folded where the types are known to be integers,
* `x = x + 1` and `x = x - 1` become the single-slot `INC_INT` / `DEC_INT`
  instructions,
* integer comparisons use dedicated opcodes,
* `while` conditions jump directly to the loop exit instead of materialising a
  temporary boolean.

Nothing is evaluated at compile time that could change program behaviour: the
optimisations above are semantics-preserving rewrites on typed nodes.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import ast
from .bytecode import FunctionCode, Module, Op, StructLayout, VariantLayout, write_varint
from .sema import (
    EnumInfo,
    FunctionInfo,
    ModuleInfo,
    SemanticAnalyzer,
    SymbolKind,
    StructInfo,
    TypedProgram,
)
from .types import Ty


class CompileError(Exception):
    pass


@dataclass
class Local:
    slot: int
    ty: Ty
    name: str


class Scope:
    def __init__(self, parent: "Scope | None" = None) -> None:
        self.parent = parent
        self.locals: dict[str, Local] = {}
        self.upvalues: dict[str, tuple[int, bool]] = {}

    def resolve(self, name: str) -> tuple[int, bool] | None:
        """Resolve a name to ``(slot, is_upvalue)``.

        Block scopes are nested inside one function scope for the whole
        function body, and a lambda body starts a *new* scope chain (its
        captures are passed as leading arguments). A name therefore resolves to
        an upvalue only when it is absent from the current chain at all; block
        nesting must not turn locals into captures.
        """
        scope: Scope | None = self
        while scope is not None:
            local = scope.locals.get(name)
            if local is not None:
                return (local.slot, False)
            scope = scope.parent
        return None


_CONVERSION_NAMES = {
    "Int": Op.TO_INT,
    "Int8": Op.TO_INT,
    "Int16": Op.TO_INT,
    "Int32": Op.TO_INT,
    "Int64": Op.TO_INT,
    "UInt8": Op.TO_INT,
    "UInt16": Op.TO_INT,
    "UInt32": Op.TO_INT,
    "UInt64": Op.TO_INT,
    "Float": Op.TO_FLOAT,
    "Float32": Op.TO_FLOAT,
    "Float64": Op.TO_FLOAT,
    "String": Op.TO_STRING,
    "Bool": Op.TO_BOOL,
    "Char": Op.TO_CHAR,
}


class Compiler:
    """Compiles one module of typed AST into :class:`bytecode.Module`."""

    def __init__(self, program: TypedProgram, analyzer: SemanticAnalyzer) -> None:
        self.program = program
        self.analyzer = analyzer
        self.store = program.store
        self.module = Module(name="main")
        self.const_index: dict[tuple, int] = {}
        self.struct_ids: dict[str, int] = {}
        self.variant_ids: dict[tuple[str, str], int] = {}
        self.function_ids: dict[str, int] = {}
        self.method_ids: dict[tuple[str, str], int] = {}
        self.interface_ids: dict[str, int] = {}
        self.global_slots: dict[str, int] = {}
        self.used_builtins: dict[str, int] = {}
        self.current: FunctionCode | None = None
        self.current_function = None
        self.scope: Scope | None = None
        self._slot_marks: list[int] = []
        self._next_slot = 0
        self._max_slot = 0
        self.loop_stack: list[tuple[int, list[int]]] = []
        self._loop_breaks: list[list[int]] = []
        self._loop_continues: list[list[int]] = []
        self._current_breaks: list[int] = []
        self._line = 0
        self._patch_queue: list[tuple[int, int, bool]] = []
        self.fn_map: dict[str, FunctionCode] = {}
        self._collect_layouts()

    # ------------------------------------------------------------------
    # Set up layouts, ids
    # ------------------------------------------------------------------
    def _collect_layouts(self) -> None:
        for name, struct in self.program.structs.items():
            if struct.module == -1:
                continue
            self.struct_ids[name] = len(self.module.structs)
            self.module.structs.append(
                StructLayout(name, [f[0] for f in struct.fields], len(struct.fields))
            )
        for name, enum in self.program.enums.items():
            for variant_name in enum.variants:
                self.variant_ids[(name, variant_name)] = len(self.module.variants)
                self.module.variants.append(
                    VariantLayout(variant_name, name, len(enum.variants[variant_name]))
                )
        for name, info in self.program.functions.items():
            if info.owner is not None:
                continue
            self.function_ids[info.qualified] = -1  # assigned during emission
        for owner, methods in self.program.methods.items():
            for method_name in methods:
                self.method_ids[(owner, method_name)] = len(self.module.methods)
                self.module.methods.append((owner, method_name))
        for interface_name, impls in self.program.interface_impls.items():
            interface_id = len(self.module.interface_names)
            self.module.interface_names.append(interface_name)
            self.interface_ids[interface_name] = interface_id
            table: dict[str, dict[str, int]] = {}
            for type_name, methods in impls.items():
                table[type_name] = {name: -1 for name in methods}
            self.module.interface_dispatch[interface_id] = table

    # ------------------------------------------------------------------
    # Emission helpers
    # ------------------------------------------------------------------
    def emit(self, op: Op, *operands: int) -> int:
        assert self.current is not None
        offset = len(self.current.code)
        self.current.code.append(op.value)
        for operand in operands:
            write_varint(self.current.code, operand)
        self.current.lines.append((offset, self._line))
        return offset

    def emit_jump(self, op: Op) -> int:
        """Emit a jump with a placeholder 4-byte absolute target."""
        assert self.current is not None
        offset = len(self.current.code)
        self.current.code.append(op.value)
        self.current.code.extend(b"\x00\x00\x00\x00")
        self.current.lines.append((offset, self._line))
        return offset

    def here(self) -> int:
        return len(self.current.code)  # type: ignore[union-attr]

    def add_const(self, value: object) -> int:
        key = (type(value).__name__, repr(value))
        existing = self.const_index.get(key)
        if existing is not None:
            return existing
        index = len(self.module.constants)
        self.module.constants.append(value)
        self.const_index[key] = index
        return index

    def builtin_id(self, name: str) -> int:
        existing = self.used_builtins.get(name)
        if existing is not None:
            return existing
        index = len(self.used_builtins)
        self.used_builtins[name] = index
        return index

    def line(self, span) -> None:
        if span is not None and span.file >= 0:
            self._line = span.start

    # ------------------------------------------------------------------
    # Entry
    # ------------------------------------------------------------------
    def compile(self) -> Module:
        # Reserve indices for every function first so calls can be resolved.
        for name, info in self.program.functions.items():
            if info.owner is not None:
                continue
            code = FunctionCode(info.name, len(self.module.functions), arity=len(info.param_tys))
            self.module.functions.append(code)
            # Functions are keyed by module-qualified name so two modules can
            # both declare `sum` or `repeat` without clashing.
            self.fn_map[info.qualified] = code
            # v0.3 keeps a single unqualified alias for ordinary programs.
            self.fn_map.setdefault(info.name, code)
        for owner, methods in self.program.methods.items():
            for method_name, info in methods.items():
                key = (owner, method_name)
                if key not in self.method_ids:
                    continue
                code = FunctionCode(f"{owner}.{method_name}", len(self.module.functions), arity=len(info.param_tys) + 1)
                self.module.functions.append(code)
                self.fn_map[f"{owner}.{method_name}"] = code
                self.module.method_functions[(self.method_ids[key], 0)] = code.index
        for interface_id, table in self.module.interface_dispatch.items():
            for type_name, methods in table.items():
                for method_name in methods:
                    code = self.fn_map.get(f"{type_name}.{method_name}")
                    if code is not None:
                        methods[method_name] = code.index
        entry = self.program.entry
        if entry is not None:
            self.module.entry = self.fn_map[entry.qualified].index
        # Emit bodies.
        for name, info in self.program.functions.items():
            if info.owner is not None:
                continue
            self._compile_function(info, self.fn_map[info.qualified])
        for owner, methods in self.program.methods.items():
            for method_name, info in methods.items():
                self._compile_function(info, self.fn_map[f"{owner}.{method_name}"])
        self.module.intrinsics = dict(self.used_builtins)
        return self.module

    def _compile_function(self, info: FunctionInfo, code: FunctionCode) -> None:
        decl = info.decl
        if decl is None or decl.body is None:
            return
        self.current = code
        self.current_function = info
        self.scope = Scope()
        self._line = decl.name_span.start
        self._patch_queue = []
        slot = 0
        if info.owner is not None:
            self.scope.locals["self"] = Local(0, self.store.error, "self")
            slot = 1
        self.scope.locals["self"] = self.scope.locals.get("self", Local(0, self.store.error, "self"))
        for index, param in enumerate(decl.params):
            ty = info.param_tys[index] if index < len(info.param_tys) else self.store.error
            self.scope.locals[param.name] = Local(slot, ty, param.name)
            slot += 1
        self._next_slot = slot
        self._max_slot = slot
        self._slot_marks = []
        self._loop_breaks = []
        self._loop_continues = []
        if decl.params and decl.params[-1].variadic:
            code.arity = len(decl.params) - 1
        self.compile_block_value_outer(decl.body)
        if not self._ends_with_return():
            self.emit(Op.RETURN)
        code.nlocals = max(self._max_slot, 1)
        self._finalize_code(code)
        self.current = None

    def _ends_with_return(self) -> bool:
        code = self.current.code  # type: ignore[union-attr]
        return bool(code) and code[-1] in (Op.RETURN.value, Op.HALT.value, Op.JUMP.value)

    def _finalize_code(self, code: FunctionCode) -> None:
        # Jump targets were written directly by `_retarget`; nothing else to do.
        return

    # ------------------------------------------------------------------
    # Statements
    # ------------------------------------------------------------------
    def _alloc_slot(self) -> int:
        slot = getattr(self, "_next_slot", 0)
        self._next_slot = slot + 1
        if self._next_slot > self._max_slot:
            self._max_slot = self._next_slot
        return slot

    def compile_block_value(self, block: ast.Block, keep: bool = True) -> str:
        """Compile a block; leaves the block's value on the stack."""
        self._enter_block()
        for stmt in block.statements:
            self.compile_statement(stmt)
        if block.tail is not None:
            self.compile_expr(block.tail)
        else:
            self.emit(Op.CONST_UNIT)
        self._leave_block()
        return "value"

    def compile_block_value_outer(self, block: ast.Block) -> None:
        for stmt in block.statements:
            self.compile_statement(stmt)
        if block.tail is not None:
            self.compile_expr(block.tail)
        elif not self._ends_with_return():
            self.emit(Op.CONST_UNIT)

    def _enter_block(self) -> None:
        """Blocks do not hide outer locals; only the slot high-water mark is saved."""
        self._slot_marks.append(self._next_slot)

    def _leave_block(self) -> None:
        self._next_slot = self._slot_marks.pop()

    def compile_block_statement(self, block: ast.Block) -> None:
        self._enter_block()
        for stmt in block.statements:
            self.compile_statement(stmt)
        if block.tail is not None:
            self.compile_expr(block.tail)
            self.emit(Op.POP)
        self._leave_block()

    def compile_statement(self, stmt: ast.Stmt) -> None:
        self.line(stmt.span)
        if isinstance(stmt, ast.LetStmt):
            value_ty = self.analyzer.expr_types.get(id(stmt.init)) if stmt.init else None
            ty = self.store.get(value_ty) if value_ty is not None else self.store.unit
            if stmt.init is not None:
                self.compile_expr(stmt.init)
            else:
                self.emit(Op.CONST_UNIT)
            slot = self._alloc_slot()
            self.emit(Op.STORE_LOCAL, slot)
            if isinstance(stmt.pattern, ast.BindingPattern):
                self.scope.locals[stmt.pattern.name] = Local(slot, ty, stmt.pattern.name)
            elif isinstance(stmt.pattern, (ast.TuplePattern, ast.StructPattern, ast.ListPattern)):
                self._bind_pattern_locals(stmt.pattern, slot, ty)
            return
        if isinstance(stmt, ast.ExprStmt):
            self.compile_expr(stmt.expr)
            self.emit(Op.POP)
            return
        if isinstance(stmt, ast.AssignStmt):
            self._compile_assign(stmt)
            return
        if isinstance(stmt, ast.WhileStmt):
            self._compile_while(stmt)
            return
        if isinstance(stmt, ast.ForStmt):
            self._compile_for(stmt)
            return
        if isinstance(stmt, ast.LoopStmt):
            start = self.here()
            self._push_loop()
            self.compile_block_statement(stmt.body)
            self.emit_jump_target(Op.JUMP, start)
            end = self.here()
            self._pop_loop(start, end)
            return
        if isinstance(stmt, ast.ReturnStmt):
            if stmt.value is not None:
                self.compile_expr(stmt.value)
            else:
                self.emit(Op.CONST_UNIT)
            self.emit(Op.RETURN)
            return
        if isinstance(stmt, ast.BreakStmt):
            if not self._loop_breaks:
                return
            self.current_breaks.append(self.emit_jump(Op.JUMP))
            return
        if isinstance(stmt, ast.ContinueStmt):
            if not self._loop_continues:
                return
            self.current_continues.append(self.emit_jump(Op.JUMP))
            return
        raise CompileError(f"unsupported statement {type(stmt).__name__}")

    def _retarget(self, offset: int, target: int) -> None:
        assert self.current is not None
        self.current.code[offset + 1 : offset + 5] = target.to_bytes(4, "big")

    def _bind_pattern_locals(self, pattern: ast.Pattern, slot: int, ty: Ty) -> None:
        # Destructuring binds from a temporary held in `slot`.
        if isinstance(pattern, ast.TuplePattern):
            for index, sub in enumerate(pattern.elems):
                new_slot = self._alloc_slot()
                self.emit(Op.LOAD_LOCAL, slot)
                self.emit(Op.GET_PAYLOAD, index)
                self.emit(Op.STORE_LOCAL, new_slot)
                if isinstance(sub, ast.BindingPattern):
                    self.scope.locals[sub.name] = Local(new_slot, ty, sub.name)
        elif isinstance(pattern, ast.StructPattern):
            struct = self.program.structs.get(".".join(pattern.path))
            if struct is None:
                return
            for fname, sub in pattern.fields:
                index = struct.field_index.get(fname)
                if index is None:
                    continue
                new_slot = self._alloc_slot()
                self.emit(Op.LOAD_LOCAL, slot)
                self.emit(Op.GET_FIELD, index)
                self.emit(Op.STORE_LOCAL, new_slot)
                if isinstance(sub, ast.BindingPattern):
                    self.scope.locals[sub.name] = Local(new_slot, ty, sub.name)
        elif isinstance(pattern, ast.ListPattern):
            for index, sub in enumerate(pattern.elems):
                new_slot = self._alloc_slot()
                self.emit(Op.LOAD_LOCAL, slot)
                self.emit(Op.CONST, self.add_const(index))
                self.emit(Op.INDEX)
                self.emit(Op.STORE_LOCAL, new_slot)
                if isinstance(sub, ast.BindingPattern):
                    self.scope.locals[sub.name] = Local(new_slot, ty, sub.name)

    def _compile_assign(self, stmt: ast.AssignStmt) -> None:
        target = stmt.target
        # Fast path: `x = x + 1` / `x = x - 1` on integers.
        if isinstance(target, ast.Ident) and stmt.op == "=" and isinstance(stmt.value, ast.Binary):
            binary = stmt.value
            if binary.op in ("+", "-") and isinstance(binary.left, ast.Ident) and binary.left.name == target.name:
                if isinstance(binary.right, ast.IntLit) and binary.right.value == 1:
                    local = self.scope.resolve(target.name)
                    if local is not None and not local[1]:
                        op = Op.INC_INT if binary.op == "+" else Op.DEC_INT
                        self.emit(op, local[0])
                        return
        if stmt.op != "=":
            # Lower compound assignment to a read-modify-write.
            binary_op = stmt.op.rstrip("=")
            if isinstance(target, ast.Ident):
                self.compile_expr(ast.Binary(stmt.span, binary_op, target, stmt.value))
                local = self.scope.resolve(target.name)
                if local is not None and not local[1]:
                    self.emit(Op.STORE_LOCAL, local[0])
                    return
            elif isinstance(target, ast.Field):
                self.compile_expr(target.receiver)
                self.compile_expr(ast.Binary(stmt.span, binary_op, target, stmt.value))
                struct = self._struct_of(target.receiver)
                if struct is not None:
                    self.emit(Op.SET_FIELD, struct.field_index.get(target.name, 0))
                    self.emit(Op.POP)
                return
            elif isinstance(target, ast.Index):
                self.compile_expr(target.receiver)
                self.compile_expr(target.index)
                self.compile_expr(ast.Binary(stmt.span, binary_op, target, stmt.value))
                self.emit(Op.INDEX_SET)
                return
            return
        if isinstance(target, ast.Ident):
            self.compile_expr(stmt.value)
            local = self.scope.resolve(target.name)
            if local is not None:
                if local[1]:
                    self.emit(Op.STORE_UPVALUE, local[0])
                else:
                    self.emit(Op.STORE_LOCAL, local[0])
                return
            self.emit(Op.DUP)
            slot = self.global_slots.get(target.name)
            if slot is None:
                slot = len(self.module.globals)
                self.global_slots[target.name] = slot
                self.module.globals.append(None)
                self.module.global_names.append(target.name)
            self.emit(Op.STORE_GLOBAL, slot)
            self.emit(Op.POP)
            return
        if isinstance(target, ast.Field):
            self.compile_expr(target.receiver)
            self.compile_expr(stmt.value)
            struct = self._struct_of(target.receiver)
            if struct is not None:
                self.emit(Op.SET_FIELD, struct.field_index.get(target.name, 0))
            return
        if isinstance(target, ast.Index):
            self.compile_expr(target.receiver)
            self.compile_expr(target.index)
            self.compile_expr(stmt.value)
            self.emit(Op.INDEX_SET)
            return
        raise CompileError("unsupported assignment target")

    def _struct_of(self, expr: ast.Expr) -> StructInfo | None:
        ty_id = self.analyzer.expr_types.get(id(expr))
        if ty_id is None:
            return None
        ty = self.store.get(ty_id)
        if ty.kind == "nominal":
            return self.program.structs.get(ty.name)
        return None

    def _compile_while(self, stmt: ast.WhileStmt) -> None:
        start = self.here()
        self.compile_expr(stmt.cond)
        exit_jump = self.emit_jump(Op.JUMP_IF_FALSE_POP)
        self._push_loop()
        self.compile_block_statement(stmt.body)
        self.emit_jump_target(Op.JUMP, start)
        end = self.here()
        self._retarget(exit_jump, end)
        self._pop_loop(start, end)

    def _push_loop(self) -> None:
        self._loop_breaks.append([])
        self._loop_continues.append([])

    def _pop_loop(self, continue_target: int, break_target: int) -> None:
        breaks = self._loop_breaks.pop()
        continues = self._loop_continues.pop()
        for offset in breaks:
            self._retarget(offset, break_target)
        for offset in continues:
            self._retarget(offset, continue_target)

    @property
    def current_breaks(self) -> list[int]:
        return self._loop_breaks[-1]

    @property
    def current_continues(self) -> list[int]:
        return self._loop_continues[-1]

    def emit_jump_target(self, op: Op, target: int) -> int:
        offset = self.emit_jump(op)
        self._retarget(offset, target)
        return offset

    def _compile_for(self, stmt: ast.ForStmt) -> None:
        iter_slot = self._alloc_slot()
        item_slot = self._alloc_slot()
        # The loop variable is a new binding visible in the body.
        self.compile_expr(stmt.iterable)
        self.emit(Op.ITER_NEW)
        self.emit(Op.STORE_LOCAL, iter_slot)
        self.scope = Scope(self.scope)
        elem_ty = self.store.any
        iterable_ty = self.analyzer.expr_types.get(id(stmt.iterable))
        if iterable_ty is not None:
            it = self.store.get(iterable_ty)
            if it.kind in ("list", "array", "set"):
                elem_ty = self.store.get(it.args[0])
            elif it.kind == "map":
                elem_ty = self.store.tuple_of([self.store.get(it.args[0]), self.store.get(it.args[1])])
            elif it.id == self.store.string.id:
                elem_ty = self.store.char
            else:
                elem_ty = self.store.int
        if isinstance(stmt.pattern, ast.BindingPattern):
            self.scope.locals[stmt.pattern.name] = Local(item_slot, elem_ty, stmt.pattern.name)
        start = self.here()
        self.emit(Op.LOAD_LOCAL, iter_slot)
        # Reserve ITER_NEXT with a fixed-width target; patched at loop end.
        exhausted = len(self.current.code)
        self.current.code.append(Op.ITER_NEXT.value)
        self.current.code.extend(b"\x00\x00\x00\x00")
        self.current.lines.append((exhausted, self._line))
        self.emit(Op.STORE_LOCAL, item_slot)
        if isinstance(stmt.pattern, ast.TuplePattern):
            self._bind_pattern_locals(stmt.pattern, item_slot, elem_ty)
        self._push_loop()
        self.compile_block_statement(stmt.body)
        self.emit_jump_target(Op.JUMP, start)
        end = self.here()
        self._retarget(exhausted, end)
        self._pop_loop(start, end)
        self.scope = self.scope.parent
        self._next_slot = min(self._next_slot, iter_slot)

    # ------------------------------------------------------------------
    # Expressions
    # ------------------------------------------------------------------
    def compile_expr(self, expr: ast.Expr) -> None:
        self.line(expr.span)
        ts = self.store
        if isinstance(expr, ast.IntLit):
            if expr.suffix and expr.suffix.startswith("f"):
                self.emit(Op.CONST, self.add_const(float(expr.value)))
            elif -32768 <= expr.value <= 32767:
                self.emit(Op.CONST, self.add_const(expr.value))
            else:
                self.emit(Op.CONST, self.add_const(expr.value))
            return
        if isinstance(expr, ast.FloatLit):
            self.emit(Op.CONST, self.add_const(expr.value))
            return
        if isinstance(expr, ast.StringLit):
            self.emit(Op.CONST, self.add_const(expr.value))
            return
        if isinstance(expr, ast.CharLit):
            self.emit(Op.CONST, self.add_const(expr.value))
            return
        if isinstance(expr, ast.BoolLit):
            self.emit(Op.CONST_TRUE if expr.value else Op.CONST_FALSE)
            return
        if isinstance(expr, ast.UnitLit):
            self.emit(Op.CONST_UNIT)
            return
        if isinstance(expr, ast.Ident):
            self._compile_ident(expr)
            return
        if isinstance(expr, ast.SelfExpr):
            local = self.scope.resolve("self")
            if local is None:
                raise CompileError("self outside method")
            self.emit(Op.LOAD_LOCAL, local[0])
            return
        if isinstance(expr, ast.Unary):
            self.compile_expr(expr.operand)
            if expr.op == "-":
                self.emit(Op.NEG)
            elif expr.op == "!":
                self.emit(Op.NOT)
            elif expr.op == "~":
                self.emit(Op.BIT_NOT)
            return
        if isinstance(expr, ast.Binary):
            self._compile_binary(expr)
            return
        if isinstance(expr, ast.Call):
            self._compile_call(expr)
            return
        if isinstance(expr, ast.MethodCall):
            self._compile_method_call(expr)
            return
        if isinstance(expr, ast.Field):
            self._compile_field(expr)
            return
        if isinstance(expr, ast.PathExpr):
            self._compile_field(self._path_as_field(expr))
            return
        if isinstance(expr, ast.Index):
            self.compile_expr(expr.receiver)
            self.compile_expr(expr.index)
            self.emit(Op.INDEX)
            return
        if isinstance(expr, ast.RangeExpr):
            # Lowered to `std_core.range(start, end)`; the intrinsic builds the
            # exact integer sequence so `1..10` yields 1..9 and `1..=10` 1..10.
            start = expr.lo
            if start is None:
                start = ast.IntLit(expr.span, 0)
            self.emit(Op.CONST_UNIT)
            self.compile_expr(start)
            self.compile_expr(expr.hi) if expr.hi is not None else self.emit(Op.CONST_NULL)
            self.emit(Op.CALL_INTRINSIC, self.builtin_id("intrinsic:range"), 2)
            if expr.inclusive:
                # The range built above is the receiver; no further arguments.
                self.emit(Op.CALL_INTRINSIC, self.builtin_id("intrinsic:range_inclusive"), 0)
            return
        if isinstance(expr, ast.IfExpr):
            self._compile_if(expr)
            return
        if isinstance(expr, ast.MatchExpr):
            self._compile_match(expr)
            return
        if isinstance(expr, ast.Block):
            self.compile_block_value(expr)
            return
        if isinstance(expr, ast.ListLit):
            for item in expr.elems:
                self.compile_expr(item)
            self.emit(Op.NEW_LIST, len(expr.elems))
            return
        if isinstance(expr, ast.TupleLit):
            for item in expr.elems:
                self.compile_expr(item)
            self.emit(Op.NEW_TUPLE, len(expr.elems))
            return
        if isinstance(expr, ast.StructLit):
            struct = self.program.structs.get(".".join(expr.path))
            if struct is None and expr.path:
                # `module.Type { ... }` resolves to the type's own name.
                struct = self.program.structs.get(expr.path[-1])
            if struct is None:
                raise CompileError(f"unknown struct {'.'.join(expr.path)}")
            ordered = []
            provided = {f.name: f.value for f in expr.fields}
            for fname, _ty, _public in struct.fields:
                if fname in provided:
                    self.compile_expr(provided[fname])
                else:
                    self.emit(Op.CONST_UNIT)
                ordered.append(fname)
            self.emit(Op.NEW_STRUCT, self.struct_ids[struct.name], len(ordered))
            return
        if isinstance(expr, ast.MapLit):
            for key, value in expr.entries:
                self.compile_expr(key)
                self.compile_expr(value)
            self.emit(Op.NEW_MAP, len(expr.entries))
            return
        if isinstance(expr, ast.SetLit):
            for elem in expr.elems:
                self.compile_expr(elem)
            self.emit(Op.NEW_SET, len(expr.elems))
            return
        if isinstance(expr, ast.Lambda):
            self._compile_lambda(expr)
            return
        if isinstance(expr, ast.AwaitExpr):
            self.compile_expr(expr.value)
            self.emit(Op.AWAIT)
            return
        if isinstance(expr, ast.SpawnExpr):
            # `spawn f(x)` must not run `f` here: wrap the call in a zero-argument
            # closure and let SPAWN hand that closure to a task.
            value = expr.value
            if isinstance(value, (ast.Call, ast.MethodCall)):
                thunk = ast.Lambda(value.span, [], None, value)
                self._compile_lambda(thunk)
                self.emit(Op.SPAWN, 0)
            else:
                self.compile_expr(value)
                self.emit(Op.SPAWN, 0)
            return
        if isinstance(expr, ast.Cast):
            self.compile_expr(expr.value)
            self._emit_conversion(expr.target)
            return
        if isinstance(expr, ast.TryPropagate):
            self.compile_expr(expr.value)
            self.emit(Op.TRY_UNWRAP)
            return
        if isinstance(expr, ast.GenericRef):
            self.compile_expr(expr.target)
            return
        if isinstance(expr, ast.NamedArg):
            self.compile_expr(expr.value)
            return
        raise CompileError(f"unsupported expression {type(expr).__name__}")

    def _emit_conversion(self, target: ast.TypeExpr) -> None:
        name = ""
        if isinstance(target, ast.NamedType):
            name = target.path[-1]
        elif isinstance(target, ast.OptionalType):
            return
        mapping = {
            "Int": Op.TO_INT, "Int8": Op.TO_INT, "Int16": Op.TO_INT, "Int32": Op.TO_INT, "Int64": Op.TO_INT,
            "UInt8": Op.TO_INT, "UInt16": Op.TO_INT, "UInt32": Op.TO_INT, "UInt64": Op.TO_INT,
            "Float": Op.TO_FLOAT, "Float32": Op.TO_FLOAT, "Float64": Op.TO_FLOAT,
            "String": Op.TO_STRING, "Bool": Op.TO_BOOL, "Char": Op.TO_CHAR,
        }
        op = mapping.get(name)
        if op is not None:
            self.emit(op)
        else:
            self.emit(Op.CAST, self.add_const(name))

    def _compile_ident(self, expr: ast.Ident) -> None:
        local = self.scope.resolve(expr.name)
        if local is not None:
            slot, is_upvalue = local
            self.emit(Op.LOAD_UPVALUE if is_upvalue else Op.LOAD_LOCAL, slot)
            return
        if expr.name == "None":
            self.emit(Op.NEW_VARIANT, self._variant_by_name("None", None) or 0, 0)
            return
        if expr.name in ("true", "false"):
            self.emit(Op.CONST_TRUE if expr.name == "true" else Op.CONST_FALSE)
            return
        struct = self.program.structs.get(expr.name)
        if struct is not None:
            # A bare struct name used as a constructor with no fields.
            self.emit(Op.NEW_STRUCT, self.struct_ids[struct.name], 0)
            return
        sym = self.analyzer.globals.get(expr.name)
        if sym is not None and sym.kind is SymbolKind.VARIANT:
            variant_id = self.variant_ids.get((sym.variant_of or "", sym.name))
            if variant_id is not None:
                self.emit(Op.NEW_VARIANT, variant_id, 0)
                return
        if sym is not None and sym.kind is SymbolKind.CONSTANT and isinstance(sym.decl, ast.ConstDecl):
            # Constants are inlined at every use site: no storage, no runtime cost.
            self.compile_expr(sym.decl.value)
            return
        slot = self.global_slots.get(expr.name)
        if slot is None:
            slot = len(self.module.globals)
            self.global_slots[expr.name] = slot
            self.module.globals.append(None)
            self.module.global_names.append(expr.name)
        self.emit(Op.LOAD_GLOBAL, slot)

    def _compile_binary(self, expr: ast.Binary) -> None:
        op = expr.op
        # Constant folding for integers and floats.
        if isinstance(expr.left, (ast.IntLit, ast.FloatLit)) and isinstance(expr.right, (ast.IntLit, ast.FloatLit)):
            folded = self._fold(expr)
            if folded is not None:
                self.emit(Op.CONST, self.add_const(folded))
                return
        if op in ("&&", "||"):
            self.compile_expr(expr.left)
            jump = self.emit_jump(Op.JUMP_IF_FALSE if op == "&&" else Op.JUMP_IF_TRUE)
            self.emit(Op.POP)
            self.compile_expr(expr.right)
            end = self.here()
            self._retarget(jump, end)
            return
        self.compile_expr(expr.left)
        self.compile_expr(expr.right)
        left_ty = self.analyzer.expr_types.get(id(expr.left))
        left = self.store.get(left_ty) if left_ty is not None else self.store.int
        if left.is_integer:
            fast = {
                "+": Op.ADD_INT, "-": Op.SUB_INT, "*": Op.MUL_INT,
                "<": Op.LT_INT, "<=": Op.LE_INT, ">": Op.GT_INT, ">=": Op.GE_INT,
            }.get(op)
            if fast is not None:
                self.emit(fast)
                return
            if op == "/":
                self.emit(Op.DIV)
                self.emit(Op.TO_INT)
                return
        emit = {
            "+": Op.ADD, "-": Op.SUB, "*": Op.MUL, "/": Op.DIV, "%": Op.MOD, "**": Op.POW,
            "==": Op.EQ, "!=": Op.NE, "<": Op.LT, "<=": Op.LE, ">": Op.GT, ">=": Op.GE,
            "&": Op.BIT_AND, "|": Op.BIT_OR, "^": Op.BIT_XOR, "<<": Op.SHL, ">>": Op.SHR,
        }.get(op)
        if emit is None:
            raise CompileError(f"unsupported binary operator {op}")
        self.emit(emit)

    def _fold(self, expr: ast.Binary):
        left = expr.left.value
        right = expr.right.value
        try:
            if expr.op == "+":
                result = left + right
            elif expr.op == "-":
                result = left - right
            elif expr.op == "*":
                result = left * right
            elif expr.op == "/":
                if right == 0:
                    return None
                if isinstance(left, int) and isinstance(right, int):
                    result = abs(left) // abs(right) * (1 if (left >= 0) == (right >= 0) else -1)
                else:
                    result = left / right
            elif expr.op == "%":
                if right == 0:
                    return None
                result = int(left) % int(right)
            elif expr.op == "**":
                result = left**right
            else:
                return None
        except (ArithmeticError, ValueError):
            return None
        if isinstance(result, complex):
            return None
        return result

    def _compile_if(self, expr: ast.IfExpr) -> None:
        self.compile_expr(expr.cond)
        else_jump = self.emit_jump(Op.JUMP_IF_FALSE_POP)
        self.compile_block_value(expr.then_block)
        if expr.else_branch is None:
            # `if` without `else` evaluates to Unit: discard the then-value,
            # then push Unit. The false branch must land on the push itself.
            self.emit(Op.POP)
            value_offset = self.here()
            self.emit(Op.CONST_UNIT)
            self._retarget(else_jump, value_offset)
            return
        end_jump = self.emit_jump(Op.JUMP)
        else_target = self.here()
        self._retarget(else_jump, else_target)
        self.compile_expr(expr.else_branch)
        end = self.here()
        self._retarget(end_jump, end)

    def _compile_match(self, expr: ast.MatchExpr) -> None:
        subject_slot = self._alloc_slot()
        self.compile_expr(expr.subject)
        self.emit(Op.STORE_LOCAL, subject_slot)
        self.emit(Op.CONST_UNIT)
        end_jumps: list[int] = []
        subject_ty_id = self.analyzer.expr_types.get(id(expr.subject))
        subject_ty = self.store.get(subject_ty_id) if subject_ty_id is not None else self.store.any
        for index, arm in enumerate(expr.arms):
            self.scope = Scope(self.scope)
            fail_jumps = self._compile_pattern(arm.pattern, subject_slot, subject_ty)
            if arm.guard is not None:
                self.compile_expr(arm.guard)
                fail = self.emit_jump(Op.JUMP_IF_FALSE_POP)
                fail_jumps.append(fail)
            self.compile_expr(arm.body)
            if index < len(expr.arms) - 1:
                end_jumps.append(self.emit_jump(Op.JUMP))
            else:
                pass
            next_arm = self.here()
            for jump in fail_jumps:
                self._retarget(jump, next_arm)
            self.scope = self.scope.parent
        end = self.here()
        for jump in end_jumps:
            self._retarget(jump, end)
        self._next_slot = min(self._next_slot, subject_slot)

    def _compile_pattern(
        self, pattern: ast.Pattern, subject_slot: int, subject_ty: Ty, entry_slot: int | None = None
    ) -> list[int]:
        """Emit tests for a pattern.

        Returns jump offsets for the *failure* path (each jumps when the pattern
        does not match). ``subject_slot`` holds the value under test.
        """
        fails: list[int] = []
        if isinstance(pattern, ast.WildcardPattern):
            return fails
        if isinstance(pattern, ast.BindingPattern):
            slot = entry_slot if entry_slot is not None else self._alloc_slot()
            if entry_slot is None:
                self.emit(Op.LOAD_LOCAL, subject_slot)
                self.emit(Op.STORE_LOCAL, slot)
            self.scope.locals[pattern.name] = Local(slot, subject_ty, pattern.name)
            return fails
        if isinstance(pattern, ast.LiteralPattern):
            self.emit(Op.LOAD_LOCAL, subject_slot)
            self.emit(Op.CONST, self.add_const(pattern.value))
            self.emit(Op.EQ)
            fails.append(self.emit_jump(Op.JUMP_IF_FALSE_POP))
            return fails
        if isinstance(pattern, ast.RangePattern):
            # lo <= subject < hi
            self.emit(Op.LOAD_LOCAL, subject_slot)
            self.compile_expr(pattern.lo)
            self.emit(Op.GE)
            fails.append(self.emit_jump(Op.JUMP_IF_FALSE_POP))
            self.emit(Op.LOAD_LOCAL, subject_slot)
            self.compile_expr(pattern.hi)
            self.emit(Op.LE if pattern.inclusive else Op.LT)
            fails.append(self.emit_jump(Op.JUMP_IF_FALSE_POP))
            return fails
        if isinstance(pattern, ast.VariantPattern):
            path = pattern.path
            if len(path) > 1:
                enum_name, variant = ".".join(path[:-1]), path[-1]
            else:
                variant = path[-1]
                enum_name = subject_ty.name if subject_ty.kind == "nominal" else (
                    "Option" if subject_ty.kind == "optional" else "Result" if subject_ty.kind == "result" else ""
                )
                if enum_name not in ("Option", "Result"):
                    for candidate in ("Option", "Result"):
                        if (candidate, variant) in self.variant_ids:
                            enum_name = candidate
                            break
                if variant == "None":
                    enum_name = "Option"
                if variant in ("Ok", "Err"):
                    enum_name = "Result"
            variant_id = self.variant_ids.get((enum_name, variant))
            # The id whose name matches is authoritative; ids are per-variant-name.
            variant_id = self._variant_by_name(variant, variant_id)
            if variant_id is not None:
                self.emit(Op.LOAD_LOCAL, subject_slot)
                self.emit(Op.IS_VARIANT, variant_id)
                fails.append(self.emit_jump(Op.JUMP_IF_FALSE_POP))
            for index, sub in enumerate(pattern.args):
                if isinstance(sub, ast.BindingPattern):
                    slot = self._alloc_slot()
                    self.emit(Op.LOAD_LOCAL, subject_slot)
                    self.emit(Op.GET_PAYLOAD, index)
                    self.emit(Op.STORE_LOCAL, slot)
                    self.scope.locals[sub.name] = Local(slot, self.store.any, sub.name)
                else:
                    slot = self._alloc_slot()
                    fails.extend(self._compile_pattern_extract(sub, subject_slot, index, self.store.any))
            return fails
        if isinstance(pattern, ast.TuplePattern):
            for index, sub in enumerate(pattern.elems):
                if isinstance(sub, ast.BindingPattern):
                    slot = self._alloc_slot()
                    self.emit(Op.LOAD_LOCAL, subject_slot)
                    self.emit(Op.GET_PAYLOAD, index)
                    self.emit(Op.STORE_LOCAL, slot)
                    self.scope.locals[sub.name] = Local(slot, self.store.any, sub.name)
                else:
                    fails.extend(self._compile_pattern_extract(sub, subject_slot, index, self.store.any))
            return fails
        if isinstance(pattern, ast.StructPattern):
            struct = self.program.structs.get(".".join(pattern.path))
            if struct is None:
                return fails
            for fname, sub in pattern.fields:
                index = struct.field_index.get(fname)
                if index is None:
                    continue
                slot = self._alloc_slot()
                self.emit(Op.LOAD_LOCAL, subject_slot)
                self.emit(Op.GET_FIELD, index)
                self.emit(Op.STORE_LOCAL, slot)
                if isinstance(sub, ast.BindingPattern):
                    self.scope.locals[sub.name] = Local(slot, self.store.any, sub.name)
                else:
                    fails.extend(self._compile_pattern(sub, slot, self.store.any))
            return fails
        if isinstance(pattern, ast.ListPattern):
            for index, sub in enumerate(pattern.elems):
                slot = self._alloc_slot()
                self.emit(Op.LOAD_LOCAL, subject_slot)
                self.emit(Op.CONST, self.add_const(index))
                self.emit(Op.INDEX)
                self.emit(Op.STORE_LOCAL, slot)
                if isinstance(sub, ast.BindingPattern):
                    self.scope.locals[sub.name] = Local(slot, self.store.any, sub.name)
                else:
                    fails.extend(self._compile_pattern(sub, slot, self.store.any))
            return fails
        if isinstance(pattern, ast.OrPattern):
            raise CompileError("`or` patterns are not supported by the bytecode backend yet")
        return fails

    def _variant_by_name(self, variant: str, hint: int | None) -> int | None:
        """Find the variant id for a bare variant name (`Some`, `None`, `Ok`, ...).

        Variant ids are assigned per (enum, variant) pair, and constructors emit
        ids from the same table, so matching is exact.
        """
        if hint is not None:
            return hint
        for (enum_name, name), variant_id in self.variant_ids.items():
            if name == variant:
                return variant_id
        return None

    def _compile_pattern_extract(
        self, sub: ast.Pattern, subject_slot: int, index: int, subject_ty: Ty
    ) -> list[int]:
        """Match a payload element: extract into a temporary, then test it."""
        slot = self._alloc_slot()
        self.emit(Op.LOAD_LOCAL, subject_slot)
        self.emit(Op.GET_PAYLOAD, index)
        self.emit(Op.STORE_LOCAL, slot)
        return self._compile_pattern(sub, slot, subject_ty)

    def _compile_call(self, expr: ast.Call) -> None:
        callee = expr.callee
        args = expr.args
        # Variant constructors
        name = None
        if isinstance(callee, ast.Ident):
            name = callee.name
            sym = self.analyzer.globals.get(name)
            if sym is not None and sym.kind is SymbolKind.VARIANT:
                for arg in args:
                    self.compile_expr(arg)
                variant_id = self._variant_by_name(name, self.variant_ids.get((sym.variant_of or "", name)))
                self.emit(Op.NEW_VARIANT, variant_id if variant_id is not None else 0, len(args))
                return
            if name in ("int", "float", "string", "bool", "char", "byte", "len", "print", "print_error", "panic", "input", "read_line", "assert"):
                for arg in args:
                    self.compile_expr(arg)
                self.emit(Op.CALL_BUILTIN, self.builtin_id(name), len(args))
                return
            if name in ("List", "Map", "Set") and not args:
                self.emit({"List": Op.NEW_LIST, "Map": Op.NEW_MAP, "Set": Op.NEW_SET}[name], 0)
                return
            if name in _CONVERSION_NAMES:
                for arg in args:
                    self.compile_expr(arg)
                self.emit(_CONVERSION_NAMES[name])
                return
            if name in self.program.structs:
                struct = self.program.structs[name]
                for arg in args:
                    self.compile_expr(arg)
                self.emit(Op.NEW_STRUCT, self.struct_ids[name], len(args))
                return
            info = self._lookup_function(name)
            if info is not None and info.decl is None:
                # Extern declaration: dispatch to the native symbol.
                extern = self.analyzer.extern_decls.get(info.name)
                symbol = extern.extern_name if extern is not None else info.name
                for arg in args:
                    self.compile_expr(arg.name if isinstance(arg, ast.NamedArg) else arg)
                self.emit(Op.CALL_BUILTIN, self.builtin_id(symbol), len(args))
                return
            if info is not None and info.owner is None:
                code = self.fn_map.get(info.qualified)
                if info.decl is not None and (
                    any(isinstance(a, ast.NamedArg) for a in args)
                    or len(args) < len(info.decl.params)
                ):
                    args = self._reorder_named(info, args)
                self._compile_arguments(info, args)
                self.emit(Op.CALL, code.index if code else 0, len(args))
                return
        if isinstance(callee, ast.GenericRef) and isinstance(callee.target, ast.Ident):
            name = callee.target.name
            info = self._lookup_function(name)
            if info is not None:
                code = self.fn_map.get(info.qualified)
                self._compile_arguments(info, args)
                self.emit(Op.CALL, code.index if code else 0, len(args))
                return
        if isinstance(callee, ast.PathExpr):
            callee = self._path_as_field(callee)
        if isinstance(callee, ast.Field):
            root = callee.receiver
            if isinstance(root, ast.Ident) and root.name in self.program.enums:
                enum_name = root.name
                if callee.name in self.program.enums[enum_name].variants:
                    for arg in args:
                        self.compile_expr(arg)
                    variant_id = self.variant_ids.get((enum_name, callee.name))
                    self.emit(Op.NEW_VARIANT, variant_id if variant_id is not None else 0, len(args))
                    return
        # Fallback: call a function value.
        self.compile_expr(callee)
        for arg in args:
            self.compile_expr(arg.name if isinstance(arg, ast.NamedArg) else arg)
        self.emit(Op.CALL_VALUE, len(args))

    def _compile_arguments(self, info: FunctionInfo, args: list[ast.Expr]) -> None:
        for arg in args:
            self.compile_expr(arg)

    def _reorder_named(self, info: FunctionInfo, args: list[ast.Expr]) -> list[ast.Expr]:
        decl = info.decl
        if decl is None:
            return args
        names = [p.name for p in decl.params]
        ordered: list[ast.Expr | None] = [None] * len(names)
        positional_index = 0
        for arg in args:
            if isinstance(arg, ast.NamedArg):
                if arg.name in names:
                    ordered[names.index(arg.name)] = arg.value
            else:
                while positional_index < len(ordered) and ordered[positional_index] is not None:
                    positional_index += 1
                if positional_index < len(ordered):
                    ordered[positional_index] = arg
                    positional_index += 1
        # Fill defaults from the declaration when needed.
        result: list[ast.Expr] = []
        for index, item in enumerate(ordered):
            if item is None and index < len(decl.params) and decl.params[index].default is not None:
                item = decl.params[index].default
            if item is None:
                item = ast.UnitLit(decl.span)
            result.append(item)
        while result and isinstance(result[-1], ast.UnitLit):
            result.pop()
        return result

    def _compile_method_call(self, expr: ast.MethodCall) -> None:
        # `Option.Some(x)` style variant construction parses as a method call.
        path = _as_path_of(expr.receiver)
        if path is not None:
            enum_name = ".".join(path)
            if enum_name in self.program.enums and expr.method in self.program.enums[enum_name].variants:
                for arg in expr.args:
                    self.compile_expr(arg.name if isinstance(arg, ast.NamedArg) else arg)
                variant_id = self.variant_ids.get((enum_name, expr.method))
                self.emit(Op.NEW_VARIANT, variant_id if variant_id is not None else 0, len(expr.args))
                return
        # `module.function(...)` is a call to a top-level function.
        receiver_name = (
            expr.receiver.name
            if isinstance(expr.receiver, ast.Ident)
            else (expr.receiver.segments[0] if isinstance(expr.receiver, ast.PathExpr) else None)
        )
        if receiver_name is not None:
            sym = self.analyzer.globals.get(receiver_name)
            if sym is not None and sym.kind is SymbolKind.MODULE:
                module = sym.decl
                exported = module.exports.get(expr.method) if isinstance(module, ModuleInfo) else None
                if exported is not None and exported.kind is SymbolKind.FUNCTION:
                    code = self._export_code(exported)
                    for arg in expr.args:
                        self.compile_expr(arg.name if isinstance(arg, ast.NamedArg) else arg)
                    self.emit(Op.CALL, code.index if code else 0, len(expr.args))
                    return
                if exported is not None and isinstance(exported.decl, ast.ConstDecl):
                    self.compile_expr(exported.decl.value)
                    return
        recv_ty_id = self.analyzer.expr_types.get(id(expr.receiver))
        recv_ty = self.store.get(recv_ty_id) if recv_ty_id is not None else self.store.any
        if recv_ty.kind == "interface":
            # Dynamic dispatch: the concrete type decides which body runs.
            self.compile_expr(expr.receiver)
            for arg in expr.args:
                self.compile_expr(arg.name if isinstance(arg, ast.NamedArg) else arg)
            self.emit(
                Op.CALL_INTERFACE,
                self.interface_ids.get(recv_ty.name, 0),
                self.add_const(expr.method),
                len(expr.args),
            )
            return
        # Structure/enum methods
        recv_ty = self.store.get(recv_ty_id) if recv_ty_id is not None else self.store.any
        type_name = recv_ty.name if recv_ty.kind == "nominal" else None
        if type_name is not None and (type_name, expr.method) in self.method_ids:
            # `Type.method(...)` on the type itself (associated functions such as
            # `Stack<Int>.new()`): the receiver is a type, not a value, so pass
            # `unit` in the `self` slot rather than trying to load a value.
            receiver_path = _as_path_of(expr.receiver)
            is_type_receiver = receiver_path is not None and (
                ".".join(receiver_path) in self.program.structs
                or ".".join(receiver_path) in self.program.enums
                or receiver_path[-1] in self.program.structs
                or receiver_path[-1] in self.program.enums
            )
            if is_type_receiver:
                self.emit(Op.CONST_UNIT)
            else:
                self.compile_expr(expr.receiver)
            for arg in expr.args:
                self.compile_expr(arg.name if isinstance(arg, ast.NamedArg) else arg)
            key = self.method_ids[(type_name, expr.method)]
            code_index = self.module.method_functions.get((key, 0), 0)
            self.emit(Op.CALL, code_index, len(expr.args) + 1)
            return
        # Builtin methods become intrinsic calls.
        # Fixed-width header (5 bytes) keeps VM dispatch branch-free; it is
        # appended after the receiver and arguments have been emitted.
        self.compile_expr(expr.receiver)
        for arg in expr.args:
            self.compile_expr(arg.name if isinstance(arg, ast.NamedArg) else arg)
        intrinsic = self.builtin_id(f"{recv_ty.kind}:{expr.method}")
        self.generate_call_method(intrinsic, len(expr.args))

    def _lookup_function(self, name: str):
        """Find a top-level function, preferring the one in the current module."""
        module = getattr(self.current_function, "module", 0)
        info = self.program.functions.get(f"@{module}:{name}")
        if info is not None:
            return info
        return self.program.functions.get(name)

    def _function_code(self, name: str):
        module = getattr(self.current_function, "module", 0)
        return self.fn_map.get(f"@{module}:{name}") or self.fn_map.get(name)

    def _export_code(self, sym: Symbol):
        """Function code for a module export, using the *declaring* module.

        Falling back to the unqualified name here would silently pick another
        module's function with the same name (both `std.fs.join` and
        `std.string.join` exist), so the module index of the symbol decides.
        """
        module = getattr(sym, "module", -1)
        if module is not None and module >= 0:
            found = self.fn_map.get(f"@{module}:{sym.name}")
            if found is not None:
                return found
        return self.fn_map.get(sym.name)

    def generate_call_method(self, intrinsic: int, argc: int) -> None:
        """Emit CALL_METHOD with padding so the header has a fixed width.

        The header is written in 5 bytes: opcode, intrinsic (2 bytes), argc
        (2 bytes). A fixed-width header lets the compiler insert the opcode
        immediately and lets the VM decode without branching, exactly like the
        instruction layout documented in ``docs/specification/bytecode.md``.
        """
        assert self.current is not None
        offset = len(self.current.code)
        self.current.code.append(Op.CALL_METHOD.value)
        self.current.code.extend(intrinsic.to_bytes(2, "big", signed=False))
        self.current.code.extend(argc.to_bytes(2, "big", signed=False))
        self.current.lines.append((offset, self._line))

    def _intrinsic_id(self, recv_ty: Ty, method: str) -> int:
        # Intrinsics are identified by name; the VM dispatches on the name.
        kind = recv_ty.kind
        key = f"{kind}:{method}"
        return self.builtin_id(key)

    def _path_as_field(self, expr: ast.PathExpr) -> ast.Field:
        """Rewrites `std.math.abs` into the equivalent chain of field accesses."""
        receiver: ast.Expr = ast.Ident(expr.span, expr.segments[0])
        for index, segment in enumerate(expr.segments[1:]):
            span = expr.segment_spans[index + 1] if index + 1 < len(expr.segment_spans) else expr.span
            receiver = ast.Field(receiver.span.merge(span), receiver, segment, span)
        assert isinstance(receiver, ast.Field)
        return receiver

    def _compile_field(self, expr: ast.Field) -> None:
        # Module members, enum variants and named constants are resolved before
        # looking at receiver types: they are not runtime structure accesses.
        path = expr.receiver
        if isinstance(path, ast.Ident):
            if path.name in self.program.enums and expr.name in self.program.enums[path.name].variants:
                variant_id = self.variant_ids.get((path.name, expr.name))
                self.emit(Op.NEW_VARIANT, variant_id if variant_id is not None else 0, 0)
                return
            sym = self.analyzer.globals.get(path.name)
            if sym is not None and sym.kind is SymbolKind.VARIANT:
                variant_id = self.variant_ids.get((sym.variant_of or "", path.name))
                self.emit(Op.NEW_VARIANT, variant_id if variant_id is not None else 0, 0)
                return
            if sym is not None and sym.kind is SymbolKind.MODULE:
                module = sym.decl
                exported = module.exports.get(expr.name) if isinstance(module, ModuleInfo) else None
                if exported is not None and exported.kind is SymbolKind.VARIANT:
                    variant_id = self.variant_ids.get((exported.variant_of or "", expr.name))
                    self.emit(Op.NEW_VARIANT, variant_id if variant_id is not None else 0, 0)
                    return
                if exported is not None and exported.kind is SymbolKind.FUNCTION:
                    found = self._export_code(exported)
                    self.emit(Op.MAKE_CLOSURE, found.index if found else 0, 0)
                    return
                # A module constant: emit its value inline.
                if exported is not None and exported.decl is not None and isinstance(exported.decl, ast.ConstDecl):
                    self.compile_expr(exported.decl.value)
                    return
        recv_ty_id = self.analyzer.expr_types.get(id(expr.receiver))
        recv_ty = self.store.get(recv_ty_id) if recv_ty_id is not None else self.store.any
        if recv_ty.kind == "nominal":
            struct = self.program.structs.get(recv_ty.name)
            if struct is not None:
                self.compile_expr(expr.receiver)
                index = struct.field_index.get(expr.name, 0)
                self.emit(Op.GET_FIELD, index)
                return
        self.compile_expr(expr.receiver)
        self.emit(Op.GET_FIELD, self.add_const(expr.name))

    def _compile_lambda(self, expr: ast.Lambda) -> None:
        # Closures: compile the body into a fresh function. Captured variables
        # are passed as extra leading arguments for simplicity and safety.
        outer_current = self.current
        outer_scope = self.scope
        outer_marks = self._slot_marks
        outer_next_slot = self._next_slot
        outer_max_slot = self._max_slot
        outer_patch_queue = self._patch_queue
        outer_line = self._line
        captured: dict[str, int] = {}

        def find_free(node: ast.Expr) -> None:
            for child in ast.walk_expr(node):
                if isinstance(child, ast.Ident):
                    local = self.scope.resolve(child.name) if self.scope else None
                    if local is not None and child.name not in captured:
                        captured[child.name] = local[0]

        find_free(expr.body)
        code = FunctionCode(f"<lambda@{expr.span.start}>", len(self.module.functions), arity=len(captured) + len(expr.params))
        self.module.functions.append(code)
        self.current = code
        self._line = expr.span.start
        self._patch_queue = []
        self.scope = Scope()
        slot = 0
        for name in captured:
            self.scope.locals[name] = Local(slot, self.store.any, name)
            slot += 1
        for param in expr.params:
            self.scope.locals[param.name] = Local(slot, self.store.any, param.name)
            slot += 1
        self._next_slot = slot
        self._max_slot = slot
        self._slot_marks = []
        if isinstance(expr.body, ast.Block):
            self.compile_block_value(expr.body)
        else:
            self.compile_expr(expr.body)
        self.emit(Op.RETURN)
        code.nlocals = max(self._max_slot, 1)
        self._finalize_code(code)
        # Back to the enclosing function: push captures, then the closure.
        self.current = outer_current
        self.scope = outer_scope
        self._slot_marks = outer_marks
        self._next_slot = outer_next_slot
        self._max_slot = outer_max_slot
        self._patch_queue = outer_patch_queue
        self._line = outer_line
        for name in captured:
            self.emit(Op.LOAD_LOCAL, captured[name])
        self.emit(Op.MAKE_CLOSURE, code.index, len(captured))

    # ------------------------------------------------------------------
    # Disassembly support
    # ------------------------------------------------------------------
    def build_disassembly(self) -> str:
        return self.module.disassemble(store=self.store)


def _as_path_of(expr: ast.Expr) -> list[str] | None:
    """Return the dotted path of a Field/Ident/PathExpr chain, or None."""
    if isinstance(expr, ast.PathExpr):
        return list(expr.segments)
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


def compile_program(program: TypedProgram, analyzer: SemanticAnalyzer) -> Module:
    return Compiler(program, analyzer).compile()
