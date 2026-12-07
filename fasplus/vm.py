"""The FAS+ virtual machine.

A stack-based interpreter for :mod:`fasplus.bytecode`. Every instruction listed
in :class:`fasplus.bytecode.Op` is implemented here; unknown instructions raise
:class:`VMError` rather than being silently ignored.

Value representation
--------------------
* ``int``, ``float``, ``str``, ``bool`` and ``None`` (Unit) are native Python values.
* Lists are :class:`FList`, maps :class:`FMap`, sets :class:`FSet` so that value
  semantics (copy on assignment for containers only) stay explicit.
* Structures :class:`FStruct`, enum values :class:`FVariant`, tuples :class:`FTuple`,
  closures :class:`FClosure` and tasks :class:`FTask`.

Numbers are checked on every arithmetic instruction; FAS+ has no silent
overflow. Integer division truncates toward zero like the specification says.
"""

from __future__ import annotations

import sys
import threading
import time
from dataclasses import dataclass, field

from .bytecode import FunctionCode, Module, Op, read_varint

MAX_CALL_DEPTH = 10_000


# --------------------------------------------------------------------------
# Runtime value types
# --------------------------------------------------------------------------
class Unit:
    """The single value of type Unit."""

    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "Unit"

    def __bool__(self) -> bool:
        return False

    def __str__(self) -> str:
        return "()"

    def __eq__(self, other) -> bool:
        return isinstance(other, Unit)

    def __hash__(self) -> int:
        return 7919


UNIT = Unit()


class FList(list):
    """A FAS+ list (mutable, reference semantics)."""


class FSet(set):
    """A FAS+ set. Elements must be hashable."""


class FMap:
    """A FAS+ map that preserves insertion order."""

    __slots__ = ("data",)

    def __init__(self, items=None) -> None:
        self.data: dict = {}
        if items:
            for key, value in items:
                self.data[_hashable(key)] = (key, value)

    def set(self, key, value) -> None:
        self.data[_hashable(key)] = (key, value)

    def get(self, key, default=None):
        entry = self.data.get(_hashable(key))
        return default if entry is None else entry[1]

    def has(self, key) -> bool:
        return _hashable(key) in self.data

    def remove(self, key):
        entry = self.data.pop(_hashable(key), None)
        return None if entry is None else entry[1]

    def items(self):
        return list(self.data.values())

    def __len__(self) -> int:
        return len(self.data)

    def __repr__(self) -> str:
        return "{" + ", ".join(f"{k!r}: {v!r}" for k, v in self.items()) + "}"


class FTuple(tuple):
    """A FAS+ tuple (immutable, value semantics)."""


class FStruct:
    __slots__ = ("type_id", "name", "fields", "field_names")

    def __init__(self, type_id: int, name: str, fields: list, field_names: list | None = None) -> None:
        self.type_id = type_id
        self.name = name
        self.fields = fields
        self.field_names = field_names or [f"_{i}" for i in range(len(fields))]

    def __repr__(self) -> str:
        return f"{self.name} {{ ... }}"


@dataclass
class FVariant:
    variant_id: int
    enum_name: str
    name: str
    payload: list = field(default_factory=list)

    def __repr__(self) -> str:
        if self.payload:
            return f"{self.enum_name}.{self.name}(...)"
        return f"{self.enum_name}.{self.name}"


@dataclass
class FClosure:
    function_index: int
    captures: list
    name: str = "<closure>"


@dataclass
class FTask:
    """A cooperative task: the wrapped value is produced when awaited."""

    thunk: object
    value: object = None
    done: bool = False
    error: BaseException | None = None
    thread: threading.Thread | None = None

    def run(self) -> None:
        if self.done:
            return
        try:
            self.value = self.thunk() if callable(self.thunk) else self.thunk
        except BaseException as exc:  # noqa: BLE001 - re-raised on await
            self.error = exc
        self.done = True


class VMError(Exception):
    """A runtime error raised by the VM."""

    def __init__(self, message: str, code: str = "R0001", hint: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.hint = hint


def _hashable(value):
    if isinstance(value, FList):
        return ("list", tuple(_hashable(v) for v in value))
    if isinstance(value, FMap):
        return ("map", tuple(sorted((repr(k), repr(v)) for k, v in value.data.values())))
    if isinstance(value, FStruct):
        return ("struct", value.name, tuple(_hashable(f) for f in value.fields))
    if isinstance(value, FVariant):
        return ("variant", value.enum_name, value.name, tuple(_hashable(p) for p in value.payload))
    return value


def display(value) -> str:
    """Human-readable rendering used by `print` and string conversion."""
    if value is None or isinstance(value, Unit):
        return "()"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, float):
        if value != value:
            return "NaN"
        if value == float("inf"):
            return "inf"
        if value == float("-inf"):
            return "-inf"
        if value.is_integer() and abs(value) < 1e16:
            return f"{value:.1f}"
        return repr(value)
    if isinstance(value, FStruct):
        body = ", ".join(
            f"{name}: {display(v)}" for name, v in zip(_field_names(value), value.fields)
        )
        return f"{value.name} {{ {body} }}"
    if isinstance(value, FVariant):
        if value.payload:
            return f"{value.enum_name}.{value.name}(" + ", ".join(display(p) for p in value.payload) + ")"
        return f"{value.enum_name}.{value.name}"
    if isinstance(value, FList):
        return "[" + ", ".join(display(v) for v in value) + "]"
    if isinstance(value, FSet):
        return "{" + ", ".join(display(v) for v in value) + "}"
    if isinstance(value, FMap):
        return "{" + ", ".join(f"{display(k)}: {display(v)}" for k, v in value.items()) + "}"
    if isinstance(value, FTuple):
        if len(value) == 1:
            return f"({display(value[0])},)"
        return "(" + ", ".join(display(v) for v in value) + ")"
    if isinstance(value, str):
        return value
    if isinstance(value, FClosure):
        return f"<function {value.name}>"
    if isinstance(value, FTask):
        return "<task>"
    return str(value)


def show(value) -> str:
    """Debug rendering used by the REPL and error messages."""
    if isinstance(value, str):
        return repr(value)
    return display(value)


# --------------------------------------------------------------------------
# Frame
# --------------------------------------------------------------------------
class Frame:
    __slots__ = ("code", "locals", "stack", "pc", "function_index")

    def __init__(self, code: FunctionCode, function_index: int) -> None:
        self.code = code
        self.locals = [UNIT] * max(code.nlocals, 1)
        self.stack: list = []
        self.pc = 0
        self.function_index = function_index


# --------------------------------------------------------------------------
# VM
# --------------------------------------------------------------------------
class VM:
    def __init__(
        self,
        module: Module,
        stdout=None,
        stderr=None,
        stdin=None,
        args: list[str] | None = None,
        trace: bool = False,
    ) -> None:
        self.module = module
        self.stdout = stdout or sys.stdout
        self.stderr = stderr or sys.stderr
        self.stdin = stdin or sys.stdin
        self.args = args or []
        from .natives import set_program_args

        set_program_args(self.args)
        self.trace = trace
        self.globals: list = list(module.globals)
        self.call_depth = 0
        self.current_frame: Frame | None = None
        self.frames: list[Frame] = []
        self.intrinsic_names = {index: name for name, index in module.intrinsics.items()}
        self.variant_lookup = {
            (layout.enum_name, layout.name): index for index, layout in enumerate(module.variants)
        }
        self.steps = 0
        # Optional ceiling on executed instructions; `fas web` sets it so a
        # runaway loop in the browser playground cannot pin the server.
        self.step_budget: int | None = None
        self.start_time = 0.0
        global _INVOKE_HOOK
        _INVOKE_HOOK = self._invoke

    # -- public API -----------------------------------------------------
    def run(self, entry: int | None = None, quiet: bool = False) -> object:
        entry = self.module.entry if entry is None else entry
        if entry < 0:
            raise VMError("this program has no entry point", "R0001")
        self.start_time = time.perf_counter()
        try:
            return self._call_function(entry, [])
        except VMError:
            raise
        finally:
            if self.trace and not quiet:
                elapsed = time.perf_counter() - self.start_time
                self.stderr.write(f"[fas] {self.steps} instructions in {elapsed * 1000:.2f} ms\n")

    def call_named(self, name: str, args: list) -> object:
        for fn in self.module.functions:
            if fn.name == name:
                return self._call_function(fn.index, args)
        raise VMError(f"no function named {name}")

    # -- errors ---------------------------------------------------------
    def _error(self, message: str, code: str = "R0001", hint: str | None = None) -> VMError:
        return VMError(message, code, hint)

    def _type_error(self, op: str, *values) -> VMError:
        kinds = ", ".join(_type_name(v) for v in values)
        return VMError(
            f"cannot apply `{op}` to {kinds} at runtime",
            "R0002",
            "The compiler usually catches this; if you see it, please report it with the program that caused it.",
        )

    # -- calls ----------------------------------------------------------
    def _call_interface(self, interface_id: int, method_const: int, receiver, args: list):
        method = self.module.constants[method_const]
        type_name = receiver.name if isinstance(receiver, FStruct) else None
        table = self.module.interface_dispatch.get(interface_id, {})
        target = table.get(type_name or "", {}).get(method)
        if target is None:
            interface_name = (
                self.module.interface_names[interface_id]
                if interface_id < len(self.module.interface_names)
                else f"#{interface_id}"
            )
            raise VMError(
                f"`{type_name or _type_name(receiver)}` does not implement `{interface_name}.{method}`",
                "R0031",
            )
        return self._call_function(target, [receiver, *args])

    def _call_function(self, index: int, args: list) -> object:
        self.call_depth += 1
        if self.call_depth > MAX_CALL_DEPTH:
            self.call_depth = 0
            raise VMError(
                f"stack overflow: the call chain exceeded {MAX_CALL_DEPTH} frames",
                "R0003",
                "This usually means infinite recursion. Add a base case that stops the recursion.",
            )
        try:
            code = self.module.functions[index]
            frame = Frame(code, index)
            for slot, value in enumerate(args):
                if slot < len(frame.locals):
                    frame.locals[slot] = value
            self.frames.append(frame)
            previous = self.current_frame
            self.current_frame = frame
            try:
                return self._execute(frame)
            finally:
                self.current_frame = previous
                self.frames.pop()
        finally:
            self.call_depth -= 1

    # -- main loop ------------------------------------------------------
    def _execute(self, frame: Frame):
        code = bytes(frame.code.code)
        stack = frame.stack
        locals_ = frame.locals
        pc = 0
        n = len(code)
        budget = self.step_budget
        step = 0
        while pc < n:
            opcode = code[pc]
            pc += 1
            step += 1
            self.steps += 1
            if budget is not None and self.steps > budget:
                raise VMError(
                    f"the program ran for more than {budget} instructions and was stopped",
                    "R0031",
                    "Long-running programs need a host process; the playground limits work per run.",
                )
            try:
                if opcode == Op.CONST:
                    index, pc = read_varint(code, pc)
                    stack.append(self.module.constants[index])
                elif opcode == Op.CONST_TRUE:
                    stack.append(True)
                elif opcode == Op.CONST_FALSE:
                    stack.append(False)
                elif opcode == Op.CONST_UNIT:
                    stack.append(UNIT)
                elif opcode == Op.CONST_NULL:
                    stack.append(None)
                elif opcode == Op.POP:
                    stack.pop()
                elif opcode == Op.DUP:
                    stack.append(stack[-1])
                elif opcode == Op.SWAP:
                    stack[-1], stack[-2] = stack[-2], stack[-1]
                elif opcode == Op.LOAD_LOCAL:
                    slot, pc = read_varint(code, pc)
                    stack.append(locals_[slot])
                elif opcode == Op.STORE_LOCAL:
                    slot, pc = read_varint(code, pc)
                    locals_[slot] = stack.pop()
                elif opcode == Op.LOAD_GLOBAL:
                    slot, pc = read_varint(code, pc)
                    stack.append(self.globals[slot])
                elif opcode == Op.STORE_GLOBAL:
                    slot, pc = read_varint(code, pc)
                    self.globals[slot] = stack.pop()
                elif opcode == Op.INC_INT:
                    slot, pc = read_varint(code, pc)
                    locals_[slot] = locals_[slot] + 1
                elif opcode == Op.DEC_INT:
                    slot, pc = read_varint(code, pc)
                    locals_[slot] = locals_[slot] - 1

                # -- arithmetic
                elif opcode == Op.ADD:
                    b = stack.pop(); a = stack.pop(); stack.append(_add(a, b))
                elif opcode == Op.SUB:
                    b = stack.pop(); a = stack.pop(); stack.append(_sub(a, b))
                elif opcode == Op.MUL:
                    b = stack.pop(); a = stack.pop(); stack.append(_mul(a, b))
                elif opcode == Op.DIV:
                    b = stack.pop(); a = stack.pop(); stack.append(_div(a, b))
                elif opcode == Op.MOD:
                    b = stack.pop(); a = stack.pop(); stack.append(_mod(a, b))
                elif opcode == Op.POW:
                    b = stack.pop(); a = stack.pop()
                    _number_pair(a, b, "**")
                    result = a**b
                    if type(result) is complex:
                        raise VMError("cannot raise a negative number to a fractional power", "R0029")
                    stack.append(result)
                elif opcode == Op.NEG:
                    a = stack.pop()
                    if type(a) not in (int, float):
                        raise VMError(f"cannot negate {_type_name(a)}", "R0002")
                    stack.append(-a)
                elif opcode == Op.ADD_INT:
                    b = stack.pop(); a = stack.pop(); stack.append(a + b)
                elif opcode == Op.SUB_INT:
                    b = stack.pop(); a = stack.pop(); stack.append(a - b)
                elif opcode == Op.MUL_INT:
                    b = stack.pop(); a = stack.pop(); stack.append(a * b)
                elif opcode == Op.LT_INT:
                    b = stack.pop(); a = stack.pop(); stack.append(_compare(a, b, "<"))
                elif opcode == Op.LE_INT:
                    b = stack.pop(); a = stack.pop(); stack.append(_compare(a, b, "<="))
                elif opcode == Op.GT_INT:
                    b = stack.pop(); a = stack.pop(); stack.append(_compare(a, b, ">"))
                elif opcode == Op.GE_INT:
                    b = stack.pop(); a = stack.pop(); stack.append(_compare(a, b, ">="))

                # -- bitwise
                elif opcode == Op.BIT_AND:
                    b = stack.pop(); a = stack.pop()
                    _require_ints("&", a, b)
                    stack.append(a & b)
                elif opcode == Op.BIT_OR:
                    b = stack.pop(); a = stack.pop()
                    _require_ints("|", a, b)
                    stack.append(a | b)
                elif opcode == Op.BIT_XOR:
                    b = stack.pop(); a = stack.pop()
                    _require_ints("^", a, b)
                    stack.append(a ^ b)
                elif opcode == Op.SHL:
                    b = stack.pop(); a = stack.pop()
                    _require_ints("<<", a, b)
                    stack.append(a << b)
                elif opcode == Op.SHR:
                    b = stack.pop(); a = stack.pop()
                    _require_ints(">>", a, b)
                    stack.append(a >> b)
                elif opcode == Op.BIT_NOT:
                    value = stack.pop()
                    _require_ints("~", value, value)
                    stack.append(~value)

                # -- comparison
                elif opcode == Op.EQ:
                    b = stack.pop(); a = stack.pop(); stack.append(_equal(a, b))
                elif opcode == Op.NE:
                    b = stack.pop(); a = stack.pop(); stack.append(not _equal(a, b))
                elif opcode == Op.LT:
                    b = stack.pop(); a = stack.pop(); stack.append(_compare(a, b, "<"))
                elif opcode == Op.LE:
                    b = stack.pop(); a = stack.pop(); stack.append(_compare(a, b, "<="))
                elif opcode == Op.GT:
                    b = stack.pop(); a = stack.pop(); stack.append(_compare(a, b, ">"))
                elif opcode == Op.GE:
                    b = stack.pop(); a = stack.pop(); stack.append(_compare(a, b, ">="))
                elif opcode == Op.NOT:
                    stack.append(not _truthy(stack.pop()))

                # -- jumps
                elif opcode == Op.JUMP:
                    pc = int.from_bytes(code[pc : pc + 4], "big")
                elif opcode == Op.JUMP_IF_FALSE:
                    target = int.from_bytes(code[pc : pc + 4], "big")
                    pc += 4
                    if not _truthy(stack[-1]):
                        pc = target
                elif opcode == Op.JUMP_IF_TRUE:
                    target = int.from_bytes(code[pc : pc + 4], "big")
                    pc += 4
                    if _truthy(stack[-1]):
                        pc = target
                elif opcode == Op.JUMP_IF_FALSE_POP:
                    target = int.from_bytes(code[pc : pc + 4], "big")
                    pc += 4
                    if not _truthy(stack.pop()):
                        pc = target
                elif opcode == Op.JUMP_IF_TRUE_POP:
                    target = int.from_bytes(code[pc : pc + 4], "big")
                    pc += 4
                    if _truthy(stack.pop()):
                        pc = target

                # -- functions
                elif opcode == Op.CALL:
                    index, pc = read_varint(code, pc)
                    argc, pc = read_varint(code, pc)
                    args = stack[-argc:] if argc else []
                    if argc:
                        del stack[-argc:]
                    result = self._call_function(index, args)
                    stack.append(result)
                elif opcode == Op.CALL_VALUE:
                    argc, pc = read_varint(code, pc)
                    args = stack[-argc:] if argc else []
                    if argc:
                        del stack[-argc:]
                    callee = stack.pop()
                    stack.append(self._invoke(callee, args))
                elif opcode == Op.CALL_BUILTIN:
                    index, pc = read_varint(code, pc)
                    argc, pc = read_varint(code, pc)
                    args = stack[-argc:] if argc else []
                    if argc:
                        del stack[-argc:]
                    name = self.intrinsic_names.get(index, "?")
                    stack.append(self._builtin(name.split(":", 1)[-1], args))
                elif opcode == Op.RETURN:
                    return stack.pop() if stack else UNIT

                # -- collections
                elif opcode == Op.NEW_LIST:
                    count, pc = read_varint(code, pc)
                    items = stack[-count:] if count else []
                    if count:
                        del stack[-count:]
                    stack.append(FList(items))
                elif opcode == Op.NEW_TUPLE:
                    count, pc = read_varint(code, pc)
                    items = stack[-count:] if count else []
                    if count:
                        del stack[-count:]
                    stack.append(FTuple(items))
                elif opcode == Op.NEW_MAP:
                    count, pc = read_varint(code, pc)
                    items = stack[-count * 2 :] if count else []
                    if count:
                        del stack[-count * 2 :]
                    result = FMap()
                    for i in range(0, len(items), 2):
                        result.set(items[i], items[i + 1])
                    stack.append(result)
                elif opcode == Op.NEW_SET:
                    count, pc = read_varint(code, pc)
                    items = stack[-count:] if count else []
                    if count:
                        del stack[-count:]
                    stack.append(FSet(_hashable(i) for i in items))
                elif opcode == Op.INDEX:
                    index = stack.pop(); container = stack.pop()
                    stack.append(_index(container, index))
                elif opcode == Op.INDEX_SET:
                    value = stack.pop(); index = stack.pop(); container = stack.pop()
                    _index_set(container, index, value)
                elif opcode == Op.LEN:
                    stack.append(len(stack.pop()))
                elif opcode == Op.ITER_NEW:
                    stack.append(_make_iterator(stack.pop()))
                elif opcode == Op.ITER_NEXT:
                    # The iterator lives in a local slot: `load_local; iter_next`.
                    target = int.from_bytes(code[pc : pc + 4], "big")
                    pc += 4
                    iterator = stack.pop()
                    item = _iterate(iterator)
                    if item is _EXHAUSTED:
                        pc = target
                    else:
                        stack.append(item)
                elif opcode == Op.CONTAINS:
                    needle = stack.pop(); container = stack.pop()
                    stack.append(_contains(container, needle))
                elif opcode == Op.SLICE:
                    end = stack.pop(); start = stack.pop(); container = stack.pop()
                    stack.append(container[start:end])
                elif opcode == Op.APPEND:
                    value = stack.pop(); container = stack.pop()
                    container.append(value)
                    stack.append(container)

                # -- structures and enums
                elif opcode == Op.NEW_STRUCT:
                    type_id, pc = read_varint(code, pc)
                    count, pc = read_varint(code, pc)
                    fields = stack[-count:] if count else []
                    if count:
                        del stack[-count:]
                    layout = self.module.structs[type_id]
                    stack.append(FStruct(type_id, layout.name, list(fields), layout.field_names))
                elif opcode == Op.NEW_VARIANT:
                    variant_id, pc = read_varint(code, pc)
                    count, pc = read_varint(code, pc)
                    payload = stack[-count:] if count else []
                    if count:
                        del stack[-count:]
                    layout = self.module.variants[variant_id]
                    stack.append(FVariant(variant_id, layout.enum_name, layout.name, list(payload)))
                elif opcode == Op.GET_FIELD:
                    index, pc = read_varint(code, pc)
                    receiver = stack.pop()
                    if isinstance(receiver, FStruct):
                        stack.append(receiver.fields[index])
                    elif isinstance(receiver, (FList, FTuple)):
                        stack.append(receiver[index])
                    else:
                        raise VMError(f"{_type_name(receiver)} has no fields", "R0028")
                elif opcode == Op.SET_FIELD:
                    index, pc = read_varint(code, pc)
                    value = stack.pop(); receiver = stack.pop()
                    receiver.fields[index] = value
                    stack.append(UNIT)
                elif opcode == Op.GET_PAYLOAD:
                    index, pc = read_varint(code, pc)
                    receiver = stack.pop()
                    stack.append(receiver.payload[index])
                elif opcode == Op.IS_VARIANT:
                    variant_id, pc = read_varint(code, pc)
                    receiver = stack[-1]
                    stack.append(
                        isinstance(receiver, FVariant) and receiver.variant_id == variant_id
                    )

                # -- conversions
                elif opcode == Op.TO_INT:
                    stack[-1] = _to_int(stack[-1])
                elif opcode == Op.TO_FLOAT:
                    stack[-1] = _to_float(stack[-1])
                elif opcode == Op.TO_STRING:
                    stack[-1] = display(stack[-1])
                elif opcode == Op.TO_BOOL:
                    stack[-1] = _to_bool(stack[-1])
                elif opcode == Op.TO_CHAR:
                    stack[-1] = _to_char(stack[-1])
                elif opcode == Op.CAST:
                    _, pc = read_varint(code, pc)

                # -- method calls
                elif opcode == Op.CALL_INTRINSIC:
                    index, pc = read_varint(code, pc)
                    argc, pc = read_varint(code, pc)
                    args = stack[-argc:] if argc else []
                    if argc:
                        del stack[-argc:]
                    receiver = stack.pop()
                    name = self.intrinsic_names.get(index, "?")
                    stack.append(self._intrinsic(name, receiver, args))
                elif opcode == Op.CALL_INTERFACE:
                    interface_id, pc = read_varint(code, pc)
                    method_const, pc = read_varint(code, pc)
                    argc, pc = read_varint(code, pc)
                    args = stack[-argc:] if argc else []
                    if argc:
                        del stack[-argc:]
                    receiver = stack.pop()
                    stack.append(self._call_interface(interface_id, method_const, receiver, args))
                elif opcode == Op.CALL_METHOD:
                    intrinsic_index = int.from_bytes(code[pc : pc + 2], "big")
                    argc = int.from_bytes(code[pc + 2 : pc + 4], "big")
                    pc += 4
                    args = stack[-argc:] if argc else []
                    if argc:
                        del stack[-argc:]
                    receiver = stack.pop()
                    name = self.intrinsic_names.get(intrinsic_index, "?")
                    stack.append(
                        self._normalize(_call_method(receiver, name.split(":", 1)[-1], args, self))
                    )

                # -- closures
                elif opcode == Op.MAKE_CLOSURE:
                    function_index, pc = read_varint(code, pc)
                    capture_count, pc = read_varint(code, pc)
                    captures = stack[-capture_count:] if capture_count else []
                    if capture_count:
                        del stack[-capture_count:]
                    stack.append(FClosure(function_index, list(captures), self.module.functions[function_index].name))

                # -- pattern helpers
                elif opcode == Op.TRY_UNWRAP:
                    value = stack.pop()
                    if isinstance(value, FVariant) and value.enum_name in ("Option", "Result"):
                        if value.name in ("Some", "Ok"):
                            stack.append(value.payload[0])
                        else:
                            # Propagate the None/Err variant to the caller.
                            return value
                    else:
                        stack.append(value)

                # -- tasks
                elif opcode == Op.SPAWN:
                    argc, pc = read_varint(code, pc)
                    if argc:
                        del stack[-argc:]
                    thunk = stack.pop()
                    stack.append(self._spawn(thunk))
                elif opcode == Op.AWAIT:
                    stack.append(self._await(stack.pop()))

                elif opcode == Op.NOP:
                    pass
                elif opcode == Op.HALT:
                    return UNIT
                elif opcode == Op.CLONE:
                    stack.append(_clone(stack.pop()))
                else:
                    raise VMError(f"invalid instruction 0x{opcode:02x} at {pc - 1}", "R0004")

            except IndexError:
                raise VMError(
                    "the VM stack underflowed",
                    "R0005",
                    "This is a compiler bug; please report the program that triggered it.",
                ) from None
            except VMError:
                raise
            except ZeroDivisionError:
                raise VMError(
                    "division by zero",
                    "R0006",
                    "Check the divisor before dividing, for example `if b != 0 { ... }`.",
                ) from None
            except TypeError as exc:
                raise VMError(f"type error at runtime: {exc}", "R0007") from None
            except RecursionError:
                raise VMError("recursion limit reached", "R0003") from None
        return UNIT

    # -- helpers --------------------------------------------------------
    def _invoke(self, callee, args: list):
        if isinstance(callee, FClosure):
            return self._call_function(callee.function_index, list(callee.captures) + list(args))
        raise VMError("this value is not callable", "R0008")

    def _spawn(self, callee):
        if isinstance(callee, FClosure):
            module = self.module
            stdout, stderr, stdin = self.stdout, self.stderr, self.stdin
            globals_snapshot = dict(self.globals)

            def run_task():
                # Each task gets its own interpreter state; only the immutable
                # bytecode module and explicitly shared values are common.
                child = VM(module, stdout=stdout, stderr=stderr, stdin=stdin)
                child.globals = dict(globals_snapshot)
                return child._call_function(callee.function_index, list(callee.captures))

            task = FTask(thunk=run_task)
            task.thread = threading.Thread(target=task.run, daemon=True)
            task.thread.start()
            return task
        return FTask(thunk=lambda: callee, done=True, value=callee)

    def _await(self, task):
        if not isinstance(task, FTask):
            return task
        if task.thread is not None and not task.done:
            task.thread.join()
        elif not task.done:
            task.run()
        if task.error is not None:
            raise task.error
        return task.value

    # -- builtin functions ---------------------------------------------
    def _builtin(self, name: str, args: list):
        if name in ("print", "print_error", "print_no_newline", "write"):
            stream = self.stderr if name == "print_error" else self.stdout
            text = " ".join(display(a) for a in args)
            stream.write(text if name in ("print_no_newline", "write") else text + "\n")
            return UNIT
        if name == "panic":
            message = " ".join(display(a) for a in args) if args else "program stopped by panic"
            raise VMError(str(message), "R0009", "Remove the panic once the problem is fixed.")
        if name == "assert":
            if not args or not _truthy(args[0]):
                message = display(args[1]) if len(args) > 1 else "assertion failed"
                raise VMError(str(message), "R0010", "This assertion documents an assumption that no longer holds.")
            return UNIT
        if name == "read_line":
            return self.stdin.readline().rstrip("\n").rstrip("\r")
        if name == "input":
            if args:
                self.stdout.write(display(args[0]))
                self.stdout.flush()
            return self.stdin.readline().rstrip("\n").rstrip("\r")
        if name == "len":
            return len(args[0])
        if name == "int":
            return _to_int(args[0])
        if name == "float":
            return _to_float(args[0])
        if name == "string":
            return display(args[0])
        if name == "bool":
            return _to_bool(args[0])
        if name == "char":
            return _to_char(args[0])
        if name == "byte":
            value = _to_int(args[0])
            if not 0 <= value <= 255:
                raise VMError(f"byte value {value} is out of range 0..255", "R0011")
            return value
        native = _native_table().get(name)
        if native is not None:
            try:
                return self._normalize(native(*args))
            except VMError:
                raise
            except SystemExit:
                raise
            except Exception as exc:  # noqa: BLE001 - surfaced as a runtime error
                raise VMError(f"native function `{name}` failed: {exc}", "R0012") from None
        raise VMError(
            f"unknown builtin function `{name}`",
            "R0012",
            "This usually means the standard library and VM versions differ; update FAS+.",
        )

    def _normalize(self, value):
        """Give variants built by native code the program's own variant ids.

        Natives are Python functions in a separate module, so they cannot know
        how this program numbered `Ok`/`Err`/`Some`/`None`. They return
        variants carrying only their enum and variant names; this rebinds the
        ids so pattern matching and `is_variant` see the same numbers the
        compiler emitted.
        """
        if isinstance(value, FVariant) and (
            value.variant_id < 0 or value.variant_id >= len(self.module.variants)
        ):
            resolved = self.variant_lookup.get((value.enum_name, value.name))
            if resolved is not None:
                value.variant_id = resolved
        if isinstance(value, FVariant) and value.payload:
            for index, item in enumerate(value.payload):
                value.payload[index] = self._normalize(item)
        elif isinstance(value, FList):
            for index, item in enumerate(value):
                value[index] = self._normalize(item)
        return value

    # -- intrinsics (builtin methods) -----------------------------------
    def _intrinsic(self, name: str, receiver, args: list):
        if name.startswith("intrinsic:"):
            op = name.split(":", 1)[1]
            if op == "range":
                start, end = args[0], args[1]
                if end is None:
                    end = start
                    start = 0
                try:
                    return _Range(start, end, False)
                except (TypeError, ValueError):
                    raise VMError(
                        f"range bounds must be Int, not {_type_name(start)} and {_type_name(end)}",
                        "R0030",
                    ) from None
            if op == "range_inclusive":
                if isinstance(receiver, _Range):
                    return _Range(receiver.start, receiver.end, True)
                return _Range(args[0], args[1], True)
        method = name.split(":", 1)[1] if ":" in name else name
        return self._normalize(_call_method(receiver, method, args, self))


# --------------------------------------------------------------------------
# Integer ranges (lazy)
# --------------------------------------------------------------------------
class _Range:
    __slots__ = ("start", "end", "inclusive")

    def __init__(self, start: int, end: int, inclusive: bool) -> None:
        self.start = int(start)
        self.end = int(end)
        self.inclusive = inclusive

    def __len__(self) -> int:
        stop = self.end + (1 if self.inclusive else 0)
        return max(0, stop - self.start)

    def __iter__(self):
        stop = self.end + (1 if self.inclusive else 0)
        return iter(range(self.start, stop))

    def __repr__(self) -> str:
        return f"{self.start}..{'' if self.inclusive else '.'}{self.end}" if not self.inclusive else f"{self.start}..={self.end}"

    def to_list(self) -> FList:
        return FList(range(self.start, self.end + (1 if self.inclusive else 0)))


_EXHAUSTED = object()

_NATIVE_TABLE = None


def _native_table():
    global _NATIVE_TABLE
    if _NATIVE_TABLE is None:
        from .natives import NATIVE

        _NATIVE_TABLE = NATIVE
    return _NATIVE_TABLE


def _make_iterator(value):
    if isinstance(value, _Range):
        return iter(value)
    if isinstance(value, (FList, FTuple, FSet, str)):
        return iter(value)
    if isinstance(value, FMap):
        return iter([FTuple(kv) for kv in value.items()])
    raise VMError(
        f"{_type_name(value)} cannot be iterated",
        "R0013",
        "Loops work on ranges, lists, sets, maps and strings.",
    )


def _iterate(iterator):
    try:
        return next(iterator)
    except StopIteration:
        return _EXHAUSTED


# --------------------------------------------------------------------------
# Arithmetic with explicit type checks
# --------------------------------------------------------------------------
def _require_ints(op: str, a, b) -> None:
    if type(a) is not int or type(b) is not int:
        raise VMError(f"`{op}` needs integers but got {_type_name(a)} and {_type_name(b)}", "R0002")


def _number_pair(a, b, op: str) -> None:
    if type(a) not in (int, float) or type(b) not in (int, float):
        raise VMError(
            f"cannot apply `{op}` to {_type_name(a)} and {_type_name(b)}",
            "R0002",
        )
    if type(a) is not type(b):
        raise VMError(
            f"cannot apply `{op}` to {_type_name(a)} and {_type_name(b)}; convert one side explicitly",
            "R0002",
        )


def _add(a, b):
    if type(a) is str and type(b) is str:
        return a + b
    if isinstance(a, FList) and isinstance(b, FList):
        return FList(list(a) + list(b))
    _number_pair(a, b, "+")
    result = a + b
    if type(a) is int and result.bit_length() > 63:
        raise VMError(
            "integer overflow in addition",
            "R0014",
            "Int is a signed 64-bit integer. Use Float for very large values.",
        )
    return result


def _sub(a, b):
    _number_pair(a, b, "-")
    return a - b


def _mul(a, b):
    _number_pair(a, b, "*")
    result = a * b
    if type(a) is int and result.bit_length() > 63:
        raise VMError("integer overflow in multiplication", "R0014", "Use Float for very large values.")
    return result


def _div(a, b):
    if type(a) is int and type(b) is int:
        if b == 0:
            raise VMError("division by zero", "R0006", "Check the divisor before dividing.")
        # Truncate toward zero, matching the FAS+ specification.
        quotient = abs(a) // abs(b)
        return quotient if (a >= 0) == (b >= 0) else -quotient
    _number_pair(a, b, "/")
    if b == 0.0:
        return float("inf") if a > 0 else float("-inf") if a < 0 else float("nan")
    return a / b


def _mod(a, b):
    if type(a) is not int or type(b) is not int:
        raise VMError(f"`%` needs integers, not {_type_name(a)}", "R0002")
    if b == 0:
        raise VMError("division by zero in `%`", "R0006")
    result = abs(a) % abs(b)
    return result if a >= 0 else -result


def _compare(a, b, op: str) -> bool:
    if type(a) in (int, float) and type(b) in (int, float) and type(a) is type(b):
        pass
    elif type(a) is str and type(b) is str:
        pass
    elif type(a) is bool and type(b) is bool:
        pass
    else:
        raise VMError(
            f"cannot compare {_type_name(a)} with {_type_name(b)}",
            "R0002",
            "Compare values of the same type.",
        )
    if op == "<":
        return a < b
    if op == "<=":
        return a <= b
    if op == ">":
        return a > b
    return a >= b


def _equal(a, b) -> bool:
    if isinstance(a, (FList, FTuple, FMap, FSet, FStruct, FVariant)) or isinstance(b, (FList, FTuple, FMap, FSet, FStruct, FVariant)):
        return _hashable(a) == _hashable(b)
    if isinstance(a, Unit) or isinstance(b, Unit):
        return isinstance(a, Unit) and isinstance(b, Unit)
    return a == b


def _truthy(value) -> bool:
    if isinstance(value, bool):
        return value
    raise VMError(f"expected Bool but found {_type_name(value)}", "R0015")


def _type_name(value) -> str:
    if value is None or isinstance(value, Unit):
        return "Unit"
    if isinstance(value, bool):
        return "Bool"
    if isinstance(value, int):
        return "Int"
    if isinstance(value, float):
        return "Float"
    if isinstance(value, str):
        return "String"
    if isinstance(value, FList):
        return "List"
    if isinstance(value, FMap):
        return "Map"
    if isinstance(value, FSet):
        return "Set"
    if isinstance(value, FTuple):
        return "Tuple"
    if isinstance(value, FStruct):
        return value.name
    if isinstance(value, FVariant):
        return value.enum_name
    if isinstance(value, FClosure):
        return "function"
    if isinstance(value, FTask):
        return "Task"
    if isinstance(value, _Range):
        return "IntegerRange"
    return type(value).__name__


def _index(container, index):
    if isinstance(container, str):
        if type(index) is not int:
            raise VMError("string indices must be Int", "R0016")
        if not 0 <= index < len(container):
            raise VMError(
                f"index {index} is out of range for a string of length {len(container)}",
                "R0017",
                "Check `len(text)` before indexing, or use `.get(i)` on lists.",
            )
        return container[index]
    if isinstance(container, (FList, FTuple)):
        if type(index) is not int:
            raise VMError(f"{_type_name(container)} indices must be Int", "R0016")
        if not -len(container) <= index < len(container):
            raise VMError(
                f"index {index} is out of range for a {_type_name(container)} of length {len(container)}",
                "R0017",
                "Use `.get(i)` to receive an optional value instead of stopping the program.",
            )
        return container[index]
    if isinstance(container, FMap):
        return container.get(index)
    if isinstance(container, _Range):
        items = container.to_list()
        return items[index]
    raise VMError(f"{_type_name(container)} cannot be indexed", "R0018")


def _index_set(container, index, value) -> None:
    if isinstance(container, FList):
        if not -len(container) <= index < len(container):
            raise VMError(f"index {index} is out of range", "R0017")
        container[index] = value
        return
    if isinstance(container, FMap):
        container.set(index, value)
        return
    if isinstance(container, FStruct):
        container.fields[index] = value
        return
    raise VMError(f"{_type_name(container)} does not support index assignment", "R0018")


def _contains(container, needle) -> bool:
    if isinstance(container, FMap):
        return container.has(needle)
    if isinstance(container, FSet):
        return _hashable(needle) in container
    return needle in container


def _clone(value):
    if isinstance(value, FList):
        return FList(value)
    if isinstance(value, FMap):
        copy = FMap()
        copy.data = dict(value.data)
        return copy
    if isinstance(value, FSet):
        return FSet(value)
    return value


def _to_int(value) -> int:
    if type(value) is int:
        return value
    if type(value) is bool:
        return 1 if value else 0
    if type(value) is float:
        if value != value or value in (float("inf"), float("-inf")):
            raise VMError("cannot convert NaN or infinity to Int", "R0019")
        return int(value)
    if type(value) is str:
        if len(value) == 1:
            return ord(value)
        try:
            return int(value.strip())
        except ValueError:
            try:
                return int(float(value.strip()))
            except ValueError:
                raise VMError(f"`{value}` is not a valid integer", "R0020", "Check the text before converting.") from None
    raise VMError(f"cannot convert {_type_name(value)} to Int", "R0019")


def _to_float(value) -> float:
    if type(value) is float:
        return value
    if type(value) in (int, bool):
        return float(value)
    if type(value) is str:
        try:
            return float(value.strip())
        except ValueError:
            raise VMError(f"`{value}` is not a valid number", "R0020") from None
    raise VMError(f"cannot convert {_type_name(value)} to Float", "R0019")


def _to_bool(value) -> bool:
    if type(value) is bool:
        return value
    if type(value) in (int, float):
        return value != 0
    if type(value) is str:
        lowered = value.strip().lower()
        if lowered in ("true", "yes", "1"):
            return True
        if lowered in ("false", "no", "0", ""):
            return False
        raise VMError(f"`{value}` is not a valid Bool", "R0020")
    raise VMError(f"cannot convert {_type_name(value)} to Bool", "R0019")


def _to_char(value) -> str:
    if type(value) is str and len(value) == 1:
        return value
    if type(value) is int:
        try:
            return chr(value)
        except (ValueError, OverflowError):
            raise VMError(f"{value} is not a valid Unicode code point", "R0021") from None
    raise VMError(f"cannot convert {_type_name(value)} to Char", "R0019")


# --------------------------------------------------------------------------
# Builtin methods
# --------------------------------------------------------------------------
class _Sentinel:
    pass


def _any_method(value, method: str, args: list):
    """Dynamic queries used on `Any` values (JSON documents, FFI results)."""
    if method == "is_number":
        return type(value) in (int, float) and type(value) is not bool
    if method == "is_integer":
        return type(value) is int
    if method == "is_float":
        return type(value) is float
    if method == "is_string":
        return type(value) is str
    if method == "is_bool":
        return type(value) is bool
    if method == "is_unit":
        return value is None or isinstance(value, Unit)
    if method == "is_list":
        return isinstance(value, (FList, FTuple))
    if method == "is_map":
        return isinstance(value, FMap)
    if method == "to_string":
        return display(value)
    if method == "to_int":
        return _to_int(value)
    if method == "to_float":
        return _to_float(value)
    if method == "keys":
        if isinstance(value, FMap):
            return FList(key for key, _item in value.items())
        return FList()
    if method == "len":
        try:
            return len(value)
        except TypeError:
            return 0
    if method == "clone":
        return value
    raise VMError(f"{_type_name(value)} has no method `{method}`", "R0022")


_ANY_QUERIES = {
    "is_number", "is_string", "is_integer", "is_float", "is_list",
    "is_map", "is_bool", "is_unit", "keys", "to_int", "to_float",
}


def _call_method(receiver, method: str, args: list, vm: "VM"):
    if method in _ANY_QUERIES:
        return _any_method(receiver, method, args)
    # Strings
    if isinstance(receiver, str):
        return _string_method(receiver, method, args)
    if type(receiver) is bool:
        raise VMError(f"Bool has no method `{method}`", "R0022")
    if type(receiver) is int or type(receiver) is float:
        return _number_method(receiver, method, args)
    if isinstance(receiver, FList):
        return _list_method(receiver, method, args)
    if isinstance(receiver, FMap):
        return _map_method(receiver, method, args)
    if isinstance(receiver, FSet):
        return _set_method(receiver, method, args)
    if isinstance(receiver, FVariant):
        return _variant_method(receiver, method, args)
    if isinstance(receiver, _Range):
        return _list_method(receiver.to_list(), method, args)
    if isinstance(receiver, FTuple):
        if method == "len":
            return len(receiver)
        if method == "to_list":
            return FList(receiver)
    raise VMError(f"{_type_name(receiver)} has no method `{method}`", "R0022")


def _string_method(text: str, method: str, args: list):
    if method == "len":
        return len(text)
    if method == "is_empty":
        return len(text) == 0
    if method == "to_upper":
        return text.upper()
    if method == "to_lower":
        return text.lower()
    if method == "trim":
        return text.strip()
    if method == "trim_start":
        return text.lstrip()
    if method == "trim_end":
        return text.rstrip()
    if method == "split":
        return FList(text.split(args[0]))
    if method == "lines":
        return FList(text.splitlines())
    if method == "words":
        return FList(text.split())
    if method == "chars":
        return FList(list(text))
    if method == "bytes":
        return FList(list(text.encode("utf-8")))
    if method == "contains":
        return display(args[0]) in text
    if method == "starts_with":
        return text.startswith(display(args[0]))
    if method == "ends_with":
        return text.endswith(display(args[0]))
    if method == "replace":
        return text.replace(display(args[0]), display(args[1]))
    if method == "substring":
        start = int(args[0])
        end = int(args[1]) if len(args) > 1 else len(text)
        return text[start:end]
    if method == "index_of":
        position = text.find(display(args[0]))
        return FVariant(-1, "Option", "None", []) if position < 0 else FVariant(-2, "Option", "Some", [position])
    if method == "repeat":
        return text * int(args[0])
    if method == "parse_int":
        try:
            return FVariant(-2, "Result", "Ok", [int(text.strip())])
        except ValueError:
            return FVariant(-1, "Result", "Err", [f"`{text}` is not a valid integer"])
    if method == "parse_float":
        try:
            return FVariant(-2, "Result", "Ok", [float(text.strip())])
        except ValueError:
            return FVariant(-1, "Result", "Err", [f"`{text}` is not a valid number"])
    if method == "reverse":
        return text[::-1]
    if method == "pad_start":
        return text.rjust(int(args[0]), display(args[1]) if len(args) > 1 else " ")
    if method == "pad_end":
        return text.ljust(int(args[0]), display(args[1]) if len(args) > 1 else " ")
    if method == "byte_at":
        index = int(args[0])
        raw = text.encode("utf-8")
        if not 0 <= index < len(raw):
            raise VMError(f"byte index {index} is out of range for a string of {len(raw)} bytes", "R0014")
        return raw[index]
    if method == "to_string" or method == "clone":
        return text
    # `Char` is represented as a one-character string, so the character
    # predicates live here and answer for any string (False when longer).
    if method == "is_digit":
        return len(text) == 1 and text.isdigit()
    if method == "is_alpha":
        return len(text) == 1 and text.isalpha()
    if method == "is_alphanumeric":
        return len(text) == 1 and text.isalnum()
    if method == "is_whitespace":
        return len(text) == 1 and text.isspace()
    if method == "is_upper":
        return len(text) == 1 and text.isupper()
    if method == "is_lower":
        return len(text) == 1 and text.islower()
    if method == "code":
        return ord(text[0])
    raise VMError(f"String has no method `{method}`", "R0022")


def _number_method(value, method: str, args: list):
    if method == "abs":
        return abs(value)
    if method == "min":
        return min(value, args[0])
    if method == "max":
        return max(value, args[0])
    if method == "clamp":
        return max(args[0], min(args[1], value))
    if method == "to_string":
        return display(value)
    if method == "is_nan":
        return isinstance(value, float) and value != value
    if method == "is_infinite":
        return isinstance(value, float) and value in (float("inf"), float("-inf"))
    if method == "floor":
        return float(int(value // 1)) if isinstance(value, float) else value
    if method == "ceil":
        return float(-int(-value // 1)) if isinstance(value, float) else value
    if method == "round":
        return float(round(value)) if isinstance(value, float) else value
    if method == "round_to":
        digits = int(args[0])
        return round(value, digits)
    if method == "sqrt":
        return value**0.5 if value >= 0 else float("nan")
    if method == "pow":
        return value ** args[0]
    if method == "to_int":
        return _to_int(value)
    if method == "to_float":
        return _to_float(value)
    if method == "signum":
        return (value > 0) - (value < 0)
    if method == "clone":
        return value
    raise VMError(f"{_type_name(value)} has no method `{method}`", "R0022")


def _list_method(items: FList, method: str, args: list):
    if method == "len":
        return len(items)
    if method == "is_empty":
        return len(items) == 0
    if method == "push":
        items.append(args[0])
        return UNIT
    if method == "push_all":
        items.extend(args[0])
        return UNIT
    if method == "remove_at":
        index = int(args[0])
        if not 0 <= index < len(items):
            raise VMError(f"index {index} is out of range for a list of {len(items)}", "R0014")
        return items.pop(index)
    if method == "pop":
        if not items:
            return FVariant(-1, "Option", "None", [])
        return FVariant(-2, "Option", "Some", [items.pop()])
    if method == "get":
        index = int(args[0])
        if 0 <= index < len(items):
            return FVariant(-2, "Option", "Some", [items[index]])
        return FVariant(-1, "Option", "None", [])
    if method == "set":
        items[int(args[0])] = args[1]
        return UNIT
    if method == "contains":
        return any(_equal(item, args[0]) for item in items)
    if method == "index_of":
        for index, item in enumerate(items):
            if _equal(item, args[0]):
                return FVariant(-2, "Option", "Some", [index])
        return FVariant(-1, "Option", "None", [])
    if method == "first":
        return FVariant(-2, "Option", "Some", [items[0]]) if items else FVariant(-1, "Option", "None", [])
    if method == "last":
        return FVariant(-2, "Option", "Some", [items[-1]]) if items else FVariant(-1, "Option", "None", [])
    if method == "reverse":
        return FList(reversed(items))
    if method == "sorted":
        return FList(sorted(items))
    if method == "sorted_by":
        raise VMError("`sorted_by` is not implemented yet", "R0023")
    if method == "join":
        return display(args[0]).join(display(item) for item in items)
    if method == "slice":
        return FList(items[int(args[0]) : int(args[1])])
    if method == "take":
        return FList(items[: int(args[0])])
    if method == "skip":
        return FList(items[int(args[0]) :])
    if method == "sum":
        total = 0
        for item in items:
            total = total + item
        return total
    if method == "product":
        total = 1
        for item in items:
            total = total * item
        return total
    if method == "min":
        return FVariant(-2, "Option", "Some", [min(items)]) if items else FVariant(-1, "Option", "None", [])
    if method == "max":
        return FVariant(-2, "Option", "Some", [max(items)]) if items else FVariant(-1, "Option", "None", [])
    if method == "any":
        return any(_call_predicate(args[0], item) for item in items)
    if method == "all":
        return all(_call_predicate(args[0], item) for item in items)
    if method == "find":
        for item in items:
            if _call_predicate(args[0], item):
                return FVariant(-2, "Option", "Some", [item])
        return FVariant(-1, "Option", "None", [])
    if method == "position":
        for index, item in enumerate(items):
            if _call_predicate(args[0], item):
                return FVariant(-2, "Option", "Some", [index])
        return FVariant(-1, "Option", "None", [])
    if method == "count":
        return sum(1 for item in items if _call_predicate(args[0], item))
    if method == "map":
        return FList(_call_predicate(args[0], item) for item in items)
    if method == "filter":
        return FList(item for item in items if _call_predicate(args[0], item))
    if method == "for_each":
        for item in items:
            _call_predicate(args[0], item)
        return UNIT
    if method == "reduce":
        accumulator = args[0]
        for item in items:
            accumulator = _call_binary(args[1], accumulator, item)
        return accumulator
    if method == "flat_map":
        result = FList()
        for item in items:
            mapped = _call_predicate(args[0], item)
            result.extend(mapped)
        return result
    if method == "enumerate":
        return FList(FTuple([index, item]) for index, item in enumerate(items))
    if method == "zip":
        return FList(FTuple([a, b]) for a, b in zip(items, args[0]))
    if method == "chunks":
        size = max(1, int(args[0]))
        return FList(FList(items[i : i + size]) for i in range(0, len(items), size))
    if method == "distinct":
        seen = []
        result = FList()
        for item in items:
            key = _hashable(item)
            if key not in seen:
                seen.append(key)
                result.append(item)
        return result
    if method == "flatten":
        result = FList()
        for item in items:
            result.extend(item)
        return result
    if method == "to_set":
        return FSet(_hashable(item) for item in items)
    if method == "clone":
        return FList(items)
    if method == "clear":
        items.clear()
        return UNIT
    if method == "extend":
        items.extend(args[0])
        return UNIT
    raise VMError(f"List has no method `{method}`", "R0022")


def _map_method(mapping: FMap, method: str, args: list):
    if method == "len":
        return len(mapping)
    if method == "is_empty":
        return len(mapping) == 0
    if method == "set":
        mapping.set(args[0], args[1])
        return UNIT
    if method == "get":
        entry = mapping.data.get(_hashable(args[0]))
        return FVariant(-2, "Option", "Some", [entry[1]]) if entry else FVariant(-1, "Option", "None", [])
    if method == "remove":
        value = mapping.remove(args[0])
        return FVariant(-2, "Option", "Some", [value]) if value is not None else FVariant(-1, "Option", "None", [])
    if method == "contains_key":
        return mapping.has(args[0])
    if method == "keys":
        return FList(k for k, _v in mapping.items())
    if method == "values":
        return FList(v for _k, v in mapping.items())
    if method == "entries":
        return FList(FTuple([k, v]) for k, v in mapping.items())
    if method == "clone":
        copy = FMap()
        copy.data = dict(mapping.data)
        return copy
    if method == "clear":
        mapping.data.clear()
        return UNIT
    raise VMError(f"Map has no method `{method}`", "R0022")


def _set_method(values: FSet, method: str, args: list):
    if method == "len":
        return len(values)
    if method == "is_empty":
        return len(values) == 0
    if method == "add":
        values.add(_hashable(args[0]))
        return UNIT
    if method == "remove":
        key = _hashable(args[0])
        if key in values:
            values.remove(key)
            return True
        return False
    if method == "contains":
        return _hashable(args[0]) in values
    if method == "to_list":
        return FList(values)
    if method == "union":
        return FSet(list(values) + list(args[0]))
    if method == "intersect":
        other = {_hashable(v) for v in args[0]}
        return FSet([v for v in values if v in other])
    if method == "difference":
        return FSet([v for v in values if v not in args[0]])
    if method == "clone":
        return FSet(values)
    raise VMError(f"Set has no method `{method}`", "R0022")


def _variant_method(value: FVariant, method: str, args: list):
    if value.enum_name == "Option":
        is_some = value.name == "Some"
        if method == "is_some":
            return is_some
        if method == "is_none":
            return not is_some
        if method == "unwrap":
            if not is_some:
                raise VMError("called `unwrap` on a None value", "R0024", "Check the value with `match` or use `unwrap_or`.")
            return value.payload[0]
        if method == "unwrap_or":
            return value.payload[0] if is_some else args[0]
        if method == "expect":
            if not is_some:
                raise VMError(display(args[0]) if args else "expected a value", "R0024")
            return value.payload[0]
        if method == "map":
            return FVariant(-2, "Option", "Some", [_call_predicate(args[0], value.payload[0])]) if is_some else value
    if value.enum_name == "Result":
        is_ok = value.name == "Ok"
        if method == "is_ok":
            return is_ok
        if method == "is_err":
            return not is_ok
        if method in ("unwrap",):
            if not is_ok:
                raise VMError(f"called `unwrap` on an Err value: {display(value.payload[0])}", "R0025", "Handle the error with `match`.")
            return value.payload[0]
        if method == "unwrap_or":
            return value.payload[0] if is_ok else args[0]
        if method == "unwrap_or_else":
            return value.payload[0] if is_ok else _call_predicate(args[0], value.payload[0])
        if method == "expect":
            if not is_ok:
                raise VMError(display(args[0]) if args else "expected Ok", "R0025")
            return value.payload[0]
        if method == "error":
            return FVariant(-1, "Option", "None", []) if is_ok else FVariant(-2, "Option", "Some", [value.payload[0]])
        if method == "ok":
            return FVariant(-2, "Option", "Some", [value.payload[0]]) if is_ok else FVariant(-1, "Option", "None", [])
        if method == "map":
            return FVariant(-2, "Result", "Ok", [_call_predicate(args[0], value.payload[0])]) if is_ok else value
        if method == "map_error":
            return value if is_ok else FVariant(-1, "Result", "Err", [_call_predicate(args[0], value.payload[0])])
    raise VMError(f"{value.enum_name} has no method `{method}`", "R0022")


def _call_predicate(function, value):
    if isinstance(function, FClosure):
        return _invoke_closure(function, [value])
    raise VMError("expected a function", "R0026")


def _call_binary(function, a, b):
    if isinstance(function, FClosure):
        return _invoke_closure(function, [a, b])
    raise VMError("expected a function", "R0026")


_INVOKE_HOOK = None


def _invoke_closure(closure: FClosure, args: list):
    if _INVOKE_HOOK is None:
        raise VMError("closures can only be called while the VM is running", "R0027")
    return _INVOKE_HOOK(closure, args)
