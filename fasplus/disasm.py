"""Disassembler for FAS+ bytecode."""

from __future__ import annotations

from .bytecode import OPERANDS, Op, name_of, read_varint


def _operand_size(code: bytes, offset: int, kind: str) -> int:
    if kind == "T":
        return 4
    size = 0
    while True:
        byte = code[offset + size]
        size += 1
        if not byte & 0x80:
            return size


def instruction_length(code: bytes, offset: int) -> int:
    op = code[offset]
    try:
        kinds = OPERANDS.get(Op(op), ())
    except ValueError:
        return 1
    if op == Op.CALL_METHOD.value:
        return 5
    size = 1
    for kind in kinds:
        size += _operand_size(code, offset + size, kind)
    return size


def disassemble(module, function_index: int | None = None, store=None) -> str:
    out: list[str] = []
    functions = module.functions
    if function_index is not None:
        functions = [module.functions[function_index]]
    for fn in functions:
        out.append(f"fn {fn.name}  (<{fn.index}>, arity={fn.arity}, locals={fn.nlocals})")
        code = bytes(fn.code)
        offset = 0
        while offset < len(code):
            opcode = code[offset]
            try:
                op = Op(opcode)
                kinds = OPERANDS.get(op, ())
            except ValueError:
                out.append(f"  {offset:06d}  <invalid 0x{opcode:02x}>")
                break
            parts: list[str] = []
            cursor = offset + 1
            if op is Op.CALL_METHOD:
                intrinsic = int.from_bytes(code[cursor : cursor + 2], "big")
                argc = int.from_bytes(code[cursor + 2 : cursor + 4], "big")
                name = "?"
                if module.intrinsics:
                    for key, value in module.intrinsics.items():
                        if value == intrinsic:
                            name = key
                out.append(f"  {offset:06d}  {'call_method':<18} {str(argc):<14}; {name}")
                offset = cursor + 4
                continue
            for kind in kinds:
                if kind == "T":
                    target = int.from_bytes(code[cursor : cursor + 4], "big")
                    parts.append(f"-> {target:06d}")
                    cursor += 4
                else:
                    value, cursor = read_varint(code, cursor)
                    parts.append(str(value))
            extra = ""
            if op is Op.CONST and kinds == ("N",):
                try:
                    const_index = int(parts[0])
                    value = module.constants[const_index]
                    extra = f"   ; {value!r}"
                except (ValueError, IndexError):
                    pass
            out.append(f"  {offset:06d}  {op.name.lower():<18} {' '.join(parts):<14}{extra}")
            offset = cursor
        out.append("")
    return "\n".join(out)
