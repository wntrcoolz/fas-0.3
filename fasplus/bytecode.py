"""FAS+ bytecode: instruction set, function objects and module format.

The bytecode is a compact, typed stack machine. Every instruction is a single
byte opcode followed by inline operands encoded in a compact variable-length
form. Control flow uses absolute, pre-resolved jump targets (patching happens at
the end of each function), so the VM performs no instruction decoding beyond
operand reads.

See ``docs/specification/bytecode.md`` for the full reference.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import IntEnum


class Op(IntEnum):
    # -- stack and constants
    CONST = 0x01        # const <index>
    CONST_TRUE = 0x02
    CONST_FALSE = 0x03
    CONST_UNIT = 0x04
    CONST_NULL = 0x05
    POP = 0x06
    DUP = 0x07
    SWAP = 0x08
    LOAD_LOCAL = 0x09   # load_local <slot>
    STORE_LOCAL = 0x0A  # store_local <slot>
    LOAD_GLOBAL = 0x0B  # load_global <index>
    STORE_GLOBAL = 0x0C

    # -- arithmetic
    ADD = 0x10
    SUB = 0x11
    MUL = 0x12
    DIV = 0x13
    MOD = 0x14
    POW = 0x15
    NEG = 0x16
    ADD_INT = 0x17      # fast paths chosen by the compiler when types are known
    SUB_INT = 0x18
    MUL_INT = 0x19
    LT_INT = 0x1A
    LE_INT = 0x1B
    GT_INT = 0x1C
    GE_INT = 0x1D
    INC_INT = 0x1E      # load_local n; add 1; store_local n  (loop fast path)
    DEC_INT = 0x1F

    # -- bitwise
    BIT_AND = 0x20
    BIT_OR = 0x21
    BIT_XOR = 0x22
    SHL = 0x23
    SHR = 0x24
    BIT_NOT = 0x25

    # -- comparison and logic
    EQ = 0x30
    NE = 0x31
    LT = 0x32
    LE = 0x33
    GT = 0x34
    GE = 0x35
    NOT = 0x36
    JUMP_IF_FALSE = 0x37
    JUMP_IF_TRUE = 0x38
    JUMP = 0x39
    JUMP_IF_FALSE_POP = 0x3A
    JUMP_IF_TRUE_POP = 0x3B

    # -- functions
    CALL = 0x40         # call <function index> <argc>
    CALL_VALUE = 0x41   # call_value <argc>
    RETURN = 0x42
    CALL_BUILTIN = 0x43 # call_builtin <builtin index> <argc>

    # -- collections
    NEW_LIST = 0x50     # new_list <count>
    NEW_MAP = 0x51      # new_map <count pairs>
    NEW_SET = 0x52
    NEW_TUPLE = 0x53    # new_tuple <count>
    INDEX = 0x54        # index get
    INDEX_SET = 0x55
    LEN = 0x56
    ITER_NEW = 0x57     # wrap iterable in an iterator
    ITER_NEXT = 0x58    # iter_next <jump target when exhausted>
    CONTAINS = 0x59
    SLICE = 0x5A
    APPEND = 0x5B

    # -- structures and enums
    NEW_STRUCT = 0x60   # new_struct <struct type id> <field count>
    GET_FIELD = 0x61    # get_field <field index>
    SET_FIELD = 0x62
    NEW_VARIANT = 0x63  # new_variant <variant id> <payload count>
    GET_PAYLOAD = 0x64  # get_payload <index>
    IS_VARIANT = 0x65   # is_variant <variant id>

    # -- conversions
    TO_INT = 0x70
    TO_FLOAT = 0x71
    TO_STRING = 0x72
    TO_BOOL = 0x73
    TO_CHAR = 0x74
    CAST = 0x75

    # -- methods
    CALL_METHOD = 0x80   # call_method <method id> <argc>
    CALL_INTRINSIC = 0x81  # call_intrinsic <intrinsic id> <argc>
    CALL_INTERFACE = 0x82  # call_interface <interface id> <method const> <argc>

    # -- closures and exceptions
    MAKE_CLOSURE = 0x90  # make_closure <function index> <capture count>
    LOAD_UPVALUE = 0x91
    STORE_UPVALUE = 0x92
    CLONE = 0x93

    # -- pattern matching
    MATCH_BIND = 0x95
    TRY_UNWRAP = 0x96    # propagate Err/None to the caller

    # -- tasks
    SPAWN = 0xA0         # spawn <argc>
    AWAIT = 0xA1

    # -- misc
    NOP = 0xF0
    HALT = 0xFF

    def describe(self) -> str:
        return self.name.lower()


# Operand formats: (kind, count)
# kinds: N = number (varint), T = jump target (int32 placeholder)
OPERANDS: dict[Op, tuple[str, ...]] = {
    Op.CONST: ("N",),
    Op.LOAD_LOCAL: ("N",),
    Op.STORE_LOCAL: ("N",),
    Op.LOAD_GLOBAL: ("N",),
    Op.STORE_GLOBAL: ("N",),
    Op.JUMP_IF_FALSE: ("T",),
    Op.JUMP_IF_TRUE: ("T",),
    Op.JUMP: ("T",),
    Op.JUMP_IF_FALSE_POP: ("T",),
    Op.JUMP_IF_TRUE_POP: ("T",),
    Op.CALL: ("N", "N"),
    Op.CALL_VALUE: ("N",),
    Op.CALL_BUILTIN: ("N", "N"),
    Op.NEW_LIST: ("N",),
    Op.NEW_MAP: ("N",),
    Op.NEW_SET: ("N",),
    Op.NEW_TUPLE: ("N",),
    Op.ITER_NEXT: ("T",),
    Op.NEW_STRUCT: ("N", "N"),
    Op.GET_FIELD: ("N",),
    Op.SET_FIELD: ("N",),
    Op.NEW_VARIANT: ("N", "N"),
    Op.GET_PAYLOAD: ("N",),
    Op.IS_VARIANT: ("N",),
    Op.CALL_METHOD: ("N", "N"),
    Op.CALL_INTRINSIC: ("N", "N"),
    Op.CALL_INTERFACE: ("N", "N", "N"),
    Op.MAKE_CLOSURE: ("N", "N"),
    Op.LOAD_UPVALUE: ("N",),
    Op.STORE_UPVALUE: ("N",),
    Op.SPAWN: ("N",),
    Op.INC_INT: ("N",),
    Op.DEC_INT: ("N",),
}


@dataclass
class FunctionCode:
    name: str
    index: int
    arity: int = 0
    nlocals: int = 0
    code: bytearray = field(default_factory=bytearray)
    # line numbers for debugging, one entry per instruction offset
    lines: list[tuple[int, int]] = field(default_factory=list)
    is_async: bool = False
    upvalues: list[tuple[int, int]] = field(default_factory=list)  # (from_local, index)

    def line_for(self, offset: int) -> int:
        best = 0
        for start, line in self.lines:
            if start <= offset:
                best = line
            else:
                break
        return best


@dataclass
class StructLayout:
    name: str
    field_names: list[str]
    field_count: int


@dataclass
class VariantLayout:
    name: str
    enum_name: str
    payload_count: int


@dataclass
class Module:
    """A compiled FAS+ program."""

    name: str
    constants: list = field(default_factory=list)
    functions: list[FunctionCode] = field(default_factory=list)
    structs: list[StructLayout] = field(default_factory=list)
    variants: list[VariantLayout] = field(default_factory=list)
    globals: list = field(default_factory=list)
    global_names: list[str] = field(default_factory=list)
    entry: int = -1
    methods: list[tuple[str, str]] = field(default_factory=list)  # (typename, method)
    method_functions: dict[tuple[int, int], int] = field(default_factory=dict)
    source_files: list[str] = field(default_factory=list)
    debug_lines: dict[int, int] = field(default_factory=dict)
    intrinsics: dict[str, int] = field(default_factory=dict)
    # interface id -> implementing type name -> method name -> function index
    interface_dispatch: dict[int, dict[str, dict[str, int]]] = field(default_factory=dict)
    interface_names: list[str] = field(default_factory=list)

    def disassemble(self, function_index: int | None = None, store=None) -> str:
        from .disasm import disassemble

        return disassemble(self, function_index, store)


def write_varint(out: bytearray, value: int) -> None:
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return


def read_varint(code: bytes, offset: int) -> tuple[int, int]:
    result = 0
    shift = 0
    while True:
        byte = code[offset]
        offset += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, offset
        shift += 7


# The instruction opcode -> name table is used by the VM loop and disassembler.
def name_of(opcode: int) -> str:
    try:
        return Op(opcode).name.lower()
    except ValueError:
        return f"<unknown 0x{opcode:02x}>"
