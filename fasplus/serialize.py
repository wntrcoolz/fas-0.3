"""The ``.fasc`` bytecode container format.

A compiled FAS+ program is stored as a versioned binary container so that
modules can be shipped and executed without re-compiling the source. The layout
is deliberately boring and self-describing::

    magic   "FASC"          4 bytes
    version u16 BE          1 = current format
    flags   u16 BE          reserved, must be 0
    payload length u32 BE
    payload                 utf-8 JSON document describing the module

The payload is JSON because the interesting part of a FAS+ module — the
instruction stream — is already a byte buffer, hex encoded inside the document.
Using JSON for the metadata keeps the format inspectable with ordinary tools
rather than opaque, and the loader validates every field before use.
"""

from __future__ import annotations

import json

from .bytecode import FunctionCode, Module, StructLayout, VariantLayout

MAGIC = b"FASC"
FORMAT_VERSION = 1
_MAX_PAYLOAD = 64 * 1024 * 1024


class BytecodeFormatError(Exception):
    """Raised when a ``.fasc`` file cannot be read."""


def _encode_constant(value):
    if value is None:
        return {"t": "null"}
    if value is True or value is False:
        return {"t": "bool", "v": value}
    if type(value) is int:
        return {"t": "int", "v": value}
    if type(value) is float:
        return {"t": "float", "v": repr(value)}
    if type(value) is str:
        return {"t": "str", "v": value}
    if isinstance(value, (list, tuple)):
        return {"t": "list", "v": [_encode_constant(item) for item in value]}
    raise BytecodeFormatError(f"constant of type {type(value).__name__} cannot be stored")


def _decode_constant(data):
    kind = data.get("t")
    if kind == "null":
        return None
    if kind == "bool":
        return bool(data["v"])
    if kind == "int":
        return int(data["v"])
    if kind == "float":
        return float(data["v"])
    if kind == "str":
        return str(data["v"])
    if kind == "list":
        return [_decode_constant(item) for item in data["v"]]
    raise BytecodeFormatError(f"unknown constant tag `{kind}`")


def module_to_dict(module: Module) -> dict:
    return {
        "name": module.name,
        "entry": module.entry,
        "constants": [_encode_constant(value) for value in module.constants],
        "globals": [_encode_constant(value) for value in module.globals],
        "global_names": list(module.global_names),
        "structs": [
            {"name": s.name, "fields": list(s.field_names), "count": s.field_count}
            for s in module.structs
        ],
        "variants": [
            {"name": v.name, "enum": v.enum_name, "count": v.payload_count}
            for v in module.variants
        ],
        "functions": [
            {
                "name": fn.name,
                "index": fn.index,
                "arity": fn.arity,
                "nlocals": fn.nlocals,
                "async": fn.is_async,
                "upvalues": [list(pair) for pair in fn.upvalues],
                "code": bytes(fn.code).hex(),
                "lines": [list(pair) for pair in fn.lines],
            }
            for fn in module.functions
        ],
        "methods": [list(pair) for pair in module.methods],
        "method_functions": [[list(key), value] for key, value in module.method_functions.items()],
        "intrinsics": dict(module.intrinsics),
        "interface_names": list(module.interface_names),
        "interface_dispatch": {
            str(key): value for key, value in module.interface_dispatch.items()
        },
        "source_files": list(module.source_files),
    }


def module_from_dict(data: dict) -> Module:
    try:
        module = Module(name=str(data.get("name", "main")))
        module.entry = int(data.get("entry", -1))
        module.constants = [_decode_constant(c) for c in data.get("constants", [])]
        module.globals = [_decode_constant(c) for c in data.get("globals", [])]
        module.global_names = [str(n) for n in data.get("global_names", [])]
        module.structs = [
            StructLayout(str(s["name"]), [str(f) for f in s["fields"]], int(s["count"]))
            for s in data.get("structs", [])
        ]
        module.variants = [
            VariantLayout(str(v["name"]), str(v["enum"]), int(v["count"]))
            for v in data.get("variants", [])
        ]
        for fn_data in data.get("functions", []):
            fn = FunctionCode(
                str(fn_data["name"]),
                int(fn_data["index"]),
                arity=int(fn_data.get("arity", 0)),
                nlocals=int(fn_data.get("nlocals", 0)),
                is_async=bool(fn_data.get("async", False)),
            )
            fn.code = bytearray(bytes.fromhex(fn_data.get("code", "")))
            fn.lines = [(int(a), int(b)) for a, b in fn_data.get("lines", [])]
            fn.upvalues = [(int(a), int(b)) for a, b in fn_data.get("upvalues", [])]
            module.functions.append(fn)
        module.methods = [(str(a), str(b)) for a, b in data.get("methods", [])]
        module.method_functions = {
            (int(key[0]), int(key[1])): int(value) for key, value in data.get("method_functions", [])
        }
        module.intrinsics = {str(k): int(v) for k, v in data.get("intrinsics", {}).items()}
        module.interface_names = [str(n) for n in data.get("interface_names", [])]
        module.interface_dispatch = {
            int(key): {type_name: dict(methods) for type_name, methods in value.items()}
            for key, value in data.get("interface_dispatch", {}).items()
        }
        module.source_files = [str(p) for p in data.get("source_files", [])]
    except (KeyError, TypeError, ValueError) as exc:
        raise BytecodeFormatError(f"malformed module payload: {exc}") from None
    if module.entry >= len(module.functions):
        raise BytecodeFormatError("entry function index is out of range")
    return module


def write_module(module: Module) -> bytes:
    payload = json.dumps(module_to_dict(module), separators=(",", ":")).encode("utf-8")
    if len(payload) > _MAX_PAYLOAD:
        raise BytecodeFormatError("module is too large to serialise")
    header = MAGIC + FORMAT_VERSION.to_bytes(2, "big") + (0).to_bytes(2, "big")
    return header + len(payload).to_bytes(4, "big") + payload


def read_module(data: bytes) -> Module:
    if len(data) < 12 or data[:4] != MAGIC:
        raise BytecodeFormatError("not a FAS+ bytecode file (bad magic)")
    version = int.from_bytes(data[4:6], "big")
    if version != FORMAT_VERSION:
        raise BytecodeFormatError(
            f"bytecode format version {version} is not supported by this FAS+ ({FORMAT_VERSION})"
        )
    length = int.from_bytes(data[8:12], "big")
    payload = data[12 : 12 + length]
    if len(payload) != length:
        raise BytecodeFormatError("truncated bytecode file")
    try:
        document = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BytecodeFormatError(f"corrupt bytecode payload: {exc}") from None
    return module_from_dict(document)
