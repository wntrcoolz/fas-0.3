"""End-to-end compilation pipeline used by the CLI, tests and tools.

    source text -> tokens -> AST -> typed program -> bytecode -> VM

Every stage reports diagnostics through a shared :class:`DiagnosticBag`; a stage
only runs when the previous one produced no errors, so users never see cascades
of errors caused by a single mistake.
"""

from __future__ import annotations

import io
from dataclasses import dataclass, field
from pathlib import Path

from . import ast, lexer, parser
from .compiler import Compiler, CompileError
from .diagnostics import DiagnosticBag
from .sema import SemanticAnalyzer, TypedProgram
from .source import SourceMap
from .types import TypeStore
from .vm import VM, VMError


_BUILTIN_MODULES = {"std"}


@dataclass
class CompileResult:
    sources: SourceMap
    diagnostics: DiagnosticBag
    module_ast: ast.Module | None = None
    typed: TypedProgram | None = None
    analyzer: SemanticAnalyzer | None = None
    bytecode: object = None
    ok: bool = False

    @property
    def errors(self):
        return self.diagnostics.errors if hasattr(self.diagnostics, "errors") else [
            d for d in self.diagnostics.items if d.is_error
        ]


def compile_files(
    paths: list[Path],
    sources: SourceMap | None = None,
    module_names: list[str] | None = None,
) -> CompileResult:
    """Compile a set of FAS+ source files as one program."""
    sources = sources or SourceMap()
    bag = DiagnosticBag()
    parsed: list[tuple[str, ast.Module, int]] = []
    for index, path in enumerate(paths):
        try:
            text = Path(path).read_text(encoding="utf-8")
        except OSError as exc:
            bag.error("E0000", f"cannot read `{path}`: {exc}")
            raise
        name = module_names[index] if module_names else Path(path).stem
        file_id = sources.add(str(path), text)
        tokens = lexer.tokenize(text, file_id, bag)
        module = parser.parse(tokens, bag, file_id, name)
        parsed.append((name, module, file_id))
    if bag.has_errors:
        return CompileResult(sources, bag, ok=False)
    first = parsed[0][1]
    analyzer = SemanticAnalyzer()
    typed = analyzer.analyze(parsed)
    bag.extend(analyzer.bag)
    if bag.has_errors:
        return CompileResult(sources, bag, first, typed, analyzer, ok=False)
    compiler = Compiler(typed, analyzer)
    try:
        bytecode = compiler.compile()
    except CompileError as exc:
        bag.error("C0001", f"internal compiler error: {exc}")
        return CompileResult(sources, bag, first, typed, analyzer, ok=False)
    return CompileResult(sources, bag, first, typed, analyzer, bytecode, ok=True)


def _stdlib_root() -> Path:
    return Path(__file__).resolve().parent.parent / "stdlib"


def resolve_module(name: str) -> Path | None:
    """Map an import path such as ``std.math`` to a source file."""
    stem = _stdlib_root() / Path(*name.split("."))
    for candidate in (stem.with_suffix(".fas"), stem / "mod.fas"):
        if candidate.is_file():
            return candidate
    return None


def compile_source(
    text: str,
    name: str = "main",
    path: str = "<memory>",
) -> CompileResult:
    sources = SourceMap()
    bag = DiagnosticBag()
    file_id = sources.add(path, text)
    tokens = lexer.tokenize(text, file_id, bag)
    module = parser.parse(tokens, bag, file_id, name)
    if bag.has_errors:
        return CompileResult(sources, bag, module, ok=False)
    modules: list[tuple[str, ast.Module, int]] = [(name, module, file_id)]
    # Resolve imports of standard-library modules (and any local modules).
    loaded = {name}
    pending = list(module.items)
    while pending:
        item = pending.pop()
        if isinstance(item, ast.ImportDecl):
            target = ".".join(item.path)
            if target in loaded:
                continue
            loaded.add(target)
            if target in _BUILTIN_MODULES:
                continue
            file = resolve_module(target)
            if file is None:
                bag.error(
                    "E0212",
                    f"cannot find module `{target}`",
                    item.span,
                    help="Check the module path. Standard modules include std.math, std.string, std.io, std.time, std.fs, std.json.",
                )
                continue
            text_inner = file.read_text(encoding="utf-8")
            inner_id = sources.add(str(file), text_inner)
            inner_tokens = lexer.tokenize(text_inner, inner_id, bag)
            inner_module = parser.parse(inner_tokens, bag, inner_id, target)
            modules.append((target, inner_module, inner_id))
            pending.extend(inner_module.items)
    if bag.has_errors:
        return CompileResult(sources, bag, module, ok=False)
    analyzer = SemanticAnalyzer()
    typed = analyzer.analyze(modules)
    bag.extend(analyzer.bag)
    if bag.has_errors:
        return CompileResult(sources, bag, module, typed, analyzer, ok=False)
    compiler = Compiler(typed, analyzer)
    try:
        bytecode = compiler.compile()
    except CompileError as exc:
        bag.error("C0001", f"internal compiler error: {exc}")
        return CompileResult(sources, bag, module, typed, analyzer, ok=False)
    return CompileResult(sources, bag, module, typed, analyzer, bytecode, ok=True)


def run_source(
    text: str,
    name: str = "main",
    stdout=None,
    stderr=None,
    stdin=None,
    args: list[str] | None = None,
) -> tuple[int, CompileResult]:
    """Compile and run source text. Returns (exit_code, compile_result)."""
    result = compile_source(text, name)
    if not result.ok:
        return 1, result
    machine = VM(result.bytecode, stdout=stdout, stderr=stderr, stdin=stdin, args=args)
    try:
        machine.run()
    except VMError as exc:
        if stderr is not None:
            stderr.write(f"runtime error[{exc.code}]: {exc.message}\n")
            if exc.hint:
                stderr.write(f" help: {exc.hint}\n")
        return 1, result
    return 0, result
