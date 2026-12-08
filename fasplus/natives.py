"""Native primitives exposed to FAS+ through `extern function` declarations.

Every entry in :data:`NATIVE` is the Python implementation of an exported native
symbol. FAS+ standard-library modules declare these with ``extern "name" function
...``; user code normally calls the documented wrapper in ``std.math`` and
friends instead.

Keeping the native surface small and explicit is deliberate: it is the boundary
where unsafe behaviour would live, and every function here validates its inputs
and raises :class:`NativeError` instead of letting a Python exception escape.
"""

from __future__ import annotations

import math
import os
import random
import sys
import time

from .vm import FList, FMap, FSet, FVariant, UNIT, VMError, display

CHECKED_INT = 2**63 - 1


class NativeError(VMError):
    def __init__(self, message: str, code: str = "N0001") -> None:
        super().__init__(message, code)


def _as_int(value, name: str) -> int:
    if type(value) is not int:
        raise NativeError(f"`{name}` expects an Int argument")
    return value


def _as_float(value, name: str) -> float:
    if type(value) is float:
        return value
    if type(value) is int:
        return float(value)
    raise NativeError(f"`{name}` expects a Float argument")


def _as_str(value, name: str) -> str:
    if type(value) is not str:
        raise NativeError(f"`{name}` expects a String argument")
    return value


# --------------------------------------------------------------------------
# Time
# --------------------------------------------------------------------------
def fas_now_ms() -> int:
    return int(time.monotonic() * 1000)


def fas_unix_seconds() -> float:
    return time.time()


def fas_sleep_ms(ms) -> object:
    milliseconds = _as_int(ms, "sleep")
    if milliseconds < 0:
        raise NativeError("cannot sleep for a negative duration")
    time.sleep(milliseconds / 1000.0)
    return UNIT


def fas_thread_yield() -> object:
    time.sleep(0)
    return UNIT


def fas_cpu_count() -> int:
    return os.cpu_count() or 1


def fas_thread_name() -> str:
    import threading

    return threading.current_thread().name


# --------------------------------------------------------------------------
# Maths
# --------------------------------------------------------------------------
def fas_sqrt(value) -> float:
    return math.sqrt(_as_float(value, "sqrt"))


def fas_pow(base, exponent) -> float:
    try:
        return math.pow(_as_float(base, "pow"), _as_float(exponent, "pow"))
    except (OverflowError, ValueError):
        return float("inf")


def fas_sin(value) -> float:
    return math.sin(_as_float(value, "sin"))


def fas_cos(value) -> float:
    return math.cos(_as_float(value, "cos"))


def fas_tan(value) -> float:
    return math.tan(_as_float(value, "tan"))


def fas_atan2(y, x) -> float:
    return math.atan2(_as_float(y, "atan2"), _as_float(x, "atan2"))


def fas_log(value) -> float:
    number = _as_float(value, "ln")
    return math.log(number) if number > 0 else float("nan")


def fas_log10(value) -> float:
    number = _as_float(value, "log10")
    return math.log10(number) if number > 0 else float("nan")


def fas_exp(value) -> float:
    try:
        return math.exp(_as_float(value, "exp"))
    except OverflowError:
        return float("inf")


def fas_floor(value) -> float:
    return float(math.floor(_as_float(value, "floor")))


def fas_ceil(value) -> float:
    return float(math.ceil(_as_float(value, "ceil")))


def fas_round(value) -> float:
    number = _as_float(value, "round")
    # Round half away from zero, matching the language specification.
    return float(math.floor(number + 0.5)) if number >= 0 else float(math.ceil(number - 0.5))


def fas_fmod(a, b) -> float:
    left = _as_float(a, "modulo")
    right = _as_float(b, "modulo")
    if right == 0.0:
        return float("nan")
    return math.fmod(left, right)


# --------------------------------------------------------------------------
# Environment and file system
# --------------------------------------------------------------------------
def fas_env_get(name) -> object:
    key = _as_str(name, "env_get")
    value = os.environ.get(key)
    return FVariant(-1, "Option", "None", []) if value is None else FVariant(-2, "Option", "Some", [value])


# Arguments of the running FAS+ program. Index 0 is the program name; the VM
# overwrites this when it is created, so library code never sees `sys.argv`.
_PROGRAM_ARGS: list[str] = ["fas"]


def set_program_args(args: list[str]) -> None:
    global _PROGRAM_ARGS
    _PROGRAM_ARGS = ["fas"] + list(args)


def fas_arg_count() -> int:
    return len(_PROGRAM_ARGS)


def fas_arg(index) -> str:
    position = _as_int(index, "argument")
    if 0 <= position < len(_PROGRAM_ARGS):
        return _PROGRAM_ARGS[position]
    return ""


def fas_read_file(path) -> object:
    name = _as_str(path, "read_file")
    try:
        with open(name, "r", encoding="utf-8") as handle:
            return FVariant(-2, "Result", "Ok", [handle.read()])
    except OSError as exc:
        return FVariant(-1, "Result", "Err", [f"cannot read `{name}`: {exc.strerror or exc}"])


def fas_write_file(path, contents) -> object:
    name = _as_str(path, "write_file")
    text = _as_str(contents, "write_file")
    try:
        with open(name, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        return FVariant(-2, "Result", "Ok", [UNIT])
    except OSError as exc:
        return FVariant(-1, "Result", "Err", [f"cannot write `{name}`: {exc.strerror or exc}"])


def fas_append_file(path, contents) -> object:
    name = _as_str(path, "append_file")
    text = _as_str(contents, "append_file")
    try:
        with open(name, "a", encoding="utf-8", newline="") as handle:
            handle.write(text)
        return FVariant(-2, "Result", "Ok", [UNIT])
    except OSError as exc:
        return FVariant(-1, "Result", "Err", [f"cannot append to `{name}`: {exc.strerror or exc}"])


def fas_file_exists(path) -> bool:
    return os.path.isfile(_as_str(path, "file_exists"))


def fas_remove_file(path) -> object:
    name = _as_str(path, "remove_file")
    try:
        os.remove(name)
        return FVariant(-2, "Result", "Ok", [UNIT])
    except OSError as exc:
        return FVariant(-1, "Result", "Err", [f"cannot remove `{name}`: {exc.strerror or exc}"])


def fas_list_dir(path) -> object:
    name = _as_str(path, "list_dir")
    try:
        return FVariant(-2, "Result", "Ok", [FList(sorted(os.listdir(name)))])
    except OSError as exc:
        return FVariant(-1, "Result", "Err", [f"cannot list `{name}`: {exc.strerror or exc}"])


def fas_path_join(parts) -> str:
    if not isinstance(parts, FList):
        raise NativeError("`join_paths` expects a list of strings")
    return os.path.join(*[display(part) for part in parts]) if parts else ""


def fas_path_parent(path) -> str:
    return os.path.dirname(_as_str(path, "parent"))


def fas_path_name(path) -> str:
    return os.path.basename(_as_str(path, "file_name"))


def fas_path_extension(path) -> str:
    return os.path.splitext(_as_str(path, "extension"))[1].lstrip(".")


# --------------------------------------------------------------------------
# Process
# --------------------------------------------------------------------------
def fas_exit(code) -> object:
    raise SystemExit(_as_int(code, "exit"))


def fas_panic(message) -> object:
    raise NativeError(str(display(message)), "R0009")


# --------------------------------------------------------------------------
# Random numbers (documented as non-cryptographic)
# --------------------------------------------------------------------------
_rng = random.Random()


def fas_random_float() -> float:
    return _rng.random()


def fas_random_int(low, high) -> int:
    start = _as_int(low, "random_int")
    end = _as_int(high, "random_int")
    if end < start:
        raise NativeError("random_int needs `low <= high`")
    return _rng.randint(start, end)


def fas_random_seed(seed) -> object:
    _rng.seed(_as_int(seed, "seed"))
    return UNIT


# --------------------------------------------------------------------------
# JSON
# --------------------------------------------------------------------------
def _json_escape(text: str) -> str:
    out = ['"']
    for character in text:
        if character == '"':
            out.append('\\"')
        elif character == "\\":
            out.append("\\\\")
        elif character == "\n":
            out.append("\\n")
        elif character == "\t":
            out.append("\\t")
        elif character == "\r":
            out.append("\\r")
        elif ord(character) < 0x20:
            out.append(f"\\u{ord(character):04x}")
        else:
            out.append(character)
    out.append('"')
    return "".join(out)


def to_json_string(value) -> str:
    """Serialise a FAS+ value to JSON text (the core of `std.json`)."""
    from .vm import FStruct, FTuple, Unit

    if value is None or isinstance(value, Unit):
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if type(value) is int:
        return str(value)
    if type(value) is float:
        if value != value:
            return "null"
        if value == int(value) and abs(value) < 1e16:
            return f"{int(value)}"
        return repr(value)
    if type(value) is str:
        return _json_escape(value)
    if isinstance(value, FList):
        return "[" + ",".join(to_json_string(item) for item in value) + "]"
    if isinstance(value, FTuple):
        return "[" + ",".join(to_json_string(item) for item in value) + "]"
    if isinstance(value, FMap):
        parts = []
        for key, item in value.items():
            parts.append(_json_escape(display(key)) + ":" + to_json_string(item))
        return "{" + ",".join(parts) + "}"
    if isinstance(value, FVariant):
        if value.enum_name == "Option":
            return "null" if value.name == "None" else to_json_string(value.payload[0])
        if value.enum_name == "Result":
            return to_json_string(value.payload[0])
        if value.payload:
            return to_json_string(value.payload[0])
        return _json_escape(value.name)
    if isinstance(value, FStruct):
        pairs = ", ".join(
            _json_escape(name) + ":" + to_json_string(item)
            for name, item in zip(value.field_names, value.fields)
        )
        return "{" + pairs + "}"
    return _json_escape(display(value))


def _json_pretty(value, indent: int = 0) -> str:
    from .vm import FList, FMap, FStruct, FTuple, Unit

    step = "  "
    pad = step * indent
    inner = step * (indent + 1)
    if isinstance(value, FList):
        if not value:
            return "[]"
        items = [_json_pretty(item, indent + 1) for item in value]
        return "[\n" + ",\n".join(inner + item for item in items) + "\n" + pad + "]"
    if isinstance(value, FTuple):
        return _json_pretty(FList(value), indent)
    if isinstance(value, FMap):
        if not value:
            return "{}"
        parts = [
            inner + _json_escape(display(key)) + ": " + _json_pretty(item, indent + 1)
            for key, item in value.items()
        ]
        return "{\n" + ",\n".join(parts) + "\n" + pad + "}"
    if isinstance(value, FStruct):
        if not value.fields:
            return "{}"
        parts = [
            inner + _json_escape(name) + ": " + _json_pretty(item, indent + 1)
            for name, item in zip(value.field_names, value.fields)
        ]
        return "{\n" + ",\n".join(parts) + "\n" + pad + "}"
    return to_json_string(value)


def fas_json_encode(value) -> str:
    return to_json_string(value)


def fas_json_pretty(value) -> str:
    return _json_pretty(value)


def fas_json_as_map(value):
    return value if isinstance(value, FMap) else FMap()


class _JsonParser:
    def __init__(self, text: str) -> None:
        self.text = text
        self.pos = 0

    def error(self, message: str):
        return NativeError(f"invalid JSON at position {self.pos}: {message}", "J0001")

    def skip(self) -> None:
        while self.pos < len(self.text) and self.text[self.pos] in " \t\r\n":
            self.pos += 1

    def parse(self):
        self.skip()
        value = self.value()
        self.skip()
        if self.pos != len(self.text):
            raise self.error("trailing characters")
        return value

    def value(self):
        self.skip()
        if self.pos >= len(self.text):
            raise self.error("unexpected end of input")
        character = self.text[self.pos]
        if character == "{":
            return self.object()
        if character == "[":
            return self.array()
        if character == '"':
            return self.string()
        if character in "tfn":
            return self.literal()
        return self.number()

    def literal(self):
        for word, value in (("true", True), ("false", False), ("null", UNIT)):
            if self.text.startswith(word, self.pos):
                self.pos += len(word)
                return value
        raise self.error("expected true, false or null")

    def number(self):
        start = self.pos
        if self.pos < len(self.text) and self.text[self.pos] == "-":
            self.pos += 1
        while self.pos < len(self.text) and self.text[self.pos].isdigit():
            self.pos += 1
        is_float = False
        if self.pos < len(self.text) and self.text[self.pos] == ".":
            is_float = True
            self.pos += 1
            while self.pos < len(self.text) and self.text[self.pos].isdigit():
                self.pos += 1
        if self.pos < len(self.text) and self.text[self.pos] in "eE":
            is_float = True
            self.pos += 1
            if self.pos < len(self.text) and self.text[self.pos] in "+-":
                self.pos += 1
            while self.pos < len(self.text) and self.text[self.pos].isdigit():
                self.pos += 1
        raw = self.text[start : self.pos]
        if not raw or raw == "-":
            raise self.error("expected a number")
        return float(raw) if is_float else int(raw)

    def string(self) -> str:
        if self.text[self.pos] != '"':
            raise self.error("expected a string")
        self.pos += 1
        chunks: list[str] = []
        while True:
            if self.pos >= len(self.text):
                raise self.error("unterminated string")
            character = self.text[self.pos]
            self.pos += 1
            if character == '"':
                return "".join(chunks)
            if character == "\\":
                escape = self.text[self.pos] if self.pos < len(self.text) else ""
                self.pos += 1
                mapping = {'"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}
                if escape == "u":
                    code = self.text[self.pos : self.pos + 4]
                    self.pos += 4
                    chunks.append(chr(int(code, 16)))
                elif escape in mapping:
                    chunks.append(mapping[escape])
                else:
                    raise self.error(f"unknown escape `\\{escape}`")
            else:
                chunks.append(character)

    def object(self) -> FMap:
        self.pos += 1
        result = FMap()
        self.skip()
        if self.pos < len(self.text) and self.text[self.pos] == "}":
            self.pos += 1
            return result
        while True:
            self.skip()
            key = self.string()
            self.skip()
            if self.pos >= len(self.text) or self.text[self.pos] != ":":
                raise self.error("expected `:`")
            self.pos += 1
            result.set(key, self.value())
            self.skip()
            if self.pos < len(self.text) and self.text[self.pos] == ",":
                self.pos += 1
                continue
            if self.pos < len(self.text) and self.text[self.pos] == "}":
                self.pos += 1
                return result
            raise self.error("expected `,` or `}`")

    def array(self) -> FList:
        self.pos += 1
        items = FList()
        self.skip()
        if self.pos < len(self.text) and self.text[self.pos] == "]":
            self.pos += 1
            return items
        while True:
            items.append(self.value())
            self.skip()
            if self.pos < len(self.text) and self.text[self.pos] == ",":
                self.pos += 1
                continue
            if self.pos < len(self.text) and self.text[self.pos] == "]":
                self.pos += 1
                return items
            raise self.error("expected `,` or `]`")


def fas_json_decode(text) -> object:
    source = _as_str(text, "decode")
    try:
        return FVariant(-2, "Result", "Ok", [_JsonParser(source).parse()])
    except NativeError as exc:
        return FVariant(-1, "Result", "Err", [exc.message])
    except (ValueError, IndexError) as exc:
        return FVariant(-1, "Result", "Err", [f"invalid JSON: {exc}"])


# --------------------------------------------------------------------------
# Text encoding and hashing
# --------------------------------------------------------------------------
def fas_base64_encode(text) -> str:
    import base64

    return base64.b64encode(_as_str(text, "base64_encode").encode("utf-8")).decode("ascii")


def fas_base64_decode(text) -> object:
    import base64

    try:
        return FVariant(-2, "Result", "Ok", [base64.b64decode(_as_str(text, "base64_decode"), validate=True).decode("utf-8")])
    except Exception as exc:  # noqa: BLE001 - reported as an Err value
        return FVariant(-1, "Result", "Err", [f"invalid base64: {exc}"])


def fas_hex_encode(text) -> str:
    return _as_str(text, "hex_encode").encode("utf-8").hex()


def fas_hex_decode(text) -> object:
    try:
        return FVariant(-2, "Result", "Ok", [bytes.fromhex(_as_str(text, "hex_decode")).decode("utf-8")])
    except ValueError as exc:
        return FVariant(-1, "Result", "Err", [f"invalid hex: {exc}"])


def fas_sha256(text) -> str:
    import hashlib

    return hashlib.sha256(_as_str(text, "sha256").encode("utf-8")).hexdigest()


def fas_utf8_length(text) -> int:
    return len(_as_str(text, "byte_length").encode("utf-8"))


def fas_utf8_encode(text) -> FList:
    return FList(list(_as_str(text, "to_bytes").encode("utf-8")))


def fas_utf8_decode(bytes_value) -> object:
    if not isinstance(bytes_value, FList):
        raise NativeError("`from_bytes` expects a list of integers")
    raw = bytearray()
    for value in bytes_value:
        if type(value) is not int or not 0 <= value <= 255:
            return FVariant(-1, "Result", "Err", ["byte values must be integers in 0..255"])
        raw.append(value)
    try:
        return FVariant(-2, "Result", "Ok", [bytes(raw).decode("utf-8")])
    except UnicodeDecodeError as exc:
        return FVariant(-1, "Result", "Err", [f"invalid UTF-8: {exc.reason} at byte {exc.start}"])


def fas_md5(text) -> str:
    import hashlib

    return hashlib.md5(_as_str(text, "md5").encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------
# The registry
# --------------------------------------------------------------------------
# --------------------------------------------------------------------------
# Website and playground (`fas web`)
# --------------------------------------------------------------------------
def fas_web_archive() -> int:
    """Size in bytes of the toolchain download the website serves."""
    from .web import build_archive

    return len(build_archive())


def fas_web_archive_members() -> FList:
    """Archive-relative names of every file in the download."""
    from .web import ROOT, VERSION, _archive_members

    return FList([f"fasplus-{VERSION}/{p.relative_to(ROOT).as_posix()}" for p in _archive_members()])


def fas_web_run(source) -> FMap:
    """Compiles and runs FAS+ source the way the browser playground does."""
    from .web import run_playground

    text = _as_str(source, "source")
    result = run_playground(text)
    payload = FMap()
    for key, value in result.items():
        payload.set(key, value)
    return payload


def fas_web_markdown(text) -> str:
    """Renders the Markdown subset used by the documentation as HTML."""
    from .web import render_markdown

    return render_markdown(_as_str(text, "text"))


def fas_web_install_script(base) -> str:
    """The install.sh a visitor at `base` should pipe into a shell."""
    from .web import install_script

    return install_script(_as_str(base, "base"))


def fas_web_install_ps1(base) -> str:
    """The install.ps1 a Windows visitor at `base` should pipe into PowerShell."""
    from .web import install_ps1

    return install_ps1(_as_str(base, "base"))


NATIVE = {
    # time
    "fas_now_ms": fas_now_ms,
    "fas_unix_seconds": fas_unix_seconds,
    "fas_sleep_ms": fas_sleep_ms,
    # maths
    "fas_sqrt": fas_sqrt,
    "fas_pow": fas_pow,
    "fas_sin": fas_sin,
    "fas_cos": fas_cos,
    "fas_tan": fas_tan,
    "fas_atan2": fas_atan2,
    "fas_log": fas_log,
    "fas_log10": fas_log10,
    "fas_exp": fas_exp,
    "fas_floor": fas_floor,
    "fas_ceil": fas_ceil,
    "fas_round": fas_round,
    "fas_fmod": fas_fmod,
    # environment
    "fas_env_get": fas_env_get,
    "fas_arg_count": fas_arg_count,
    "fas_arg": fas_arg,
    "fas_exit": fas_exit,
    "fas_panic": fas_panic,
    # files
    "fas_read_file": fas_read_file,
    "fas_write_file": fas_write_file,
    "fas_append_file": fas_append_file,
    "fas_file_exists": fas_file_exists,
    "fas_remove_file": fas_remove_file,
    "fas_list_dir": fas_list_dir,
    "fas_path_join": fas_path_join,
    "fas_path_parent": fas_path_parent,
    "fas_path_name": fas_path_name,
    "fas_path_extension": fas_path_extension,
    # threads
    "fas_thread_yield": fas_thread_yield,
    "fas_cpu_count": fas_cpu_count,
    "fas_thread_name": fas_thread_name,
    # random
    "fas_random_float": fas_random_float,
    "fas_random_int": fas_random_int,
    "fas_random_seed": fas_random_seed,
    # json
    "fas_json_encode": fas_json_encode,
    "fas_json_pretty": fas_json_pretty,
    "fas_json_as_map": fas_json_as_map,
    "fas_json_decode": fas_json_decode,
    # encoding and hashing
    "fas_base64_encode": fas_base64_encode,
    "fas_base64_decode": fas_base64_decode,
    "fas_hex_encode": fas_hex_encode,
    "fas_hex_decode": fas_hex_decode,
    "fas_sha256": fas_sha256,
    "fas_utf8_length": fas_utf8_length,
    "fas_utf8_encode": fas_utf8_encode,
    "fas_utf8_decode": fas_utf8_decode,
    "fas_md5": fas_md5,
    # website and playground tooling (`fas web`)
    "fas_web_archive": fas_web_archive,
    "fas_web_archive_members": fas_web_archive_members,
    "fas_web_run": fas_web_run,
    "fas_web_markdown": fas_web_markdown,
    "fas_web_install_script": fas_web_install_script,
    "fas_web_install_ps1": fas_web_install_ps1,
}
