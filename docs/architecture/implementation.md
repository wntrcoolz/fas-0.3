# FAS+ Architecture

This document explains how the reference implementation is put together: which
module does what, how data flows through a compilation, and where the sharp
edges are. It is aimed at someone changing the compiler, not at someone using
the language (see `docs/specification/language.md` for that).

Everything is pure Python 3.11 with no third-party dependencies.

```
                       ┌─────────────┐
 source text ────────► │  lexer.py   │  tokens (+ doc comments)
                       └──────┬──────┘
                              ▼
                       ┌─────────────┐
                       │  parser.py  │  ast.Module per file
                       └──────┬──────┘
                              ▼
                       ┌─────────────┐
                       │  sema.py    │  TypedProgram: symbols, types,
                       └──────┬──────┘  expression types, method tables
                              ▼
                       ┌─────────────┐
                       │ compiler.py │  bytecode.Module
                       └──────┬──────┘
                              ▼
                       ┌─────────────┐
                       │   vm.py     │  runs the program
                       └─────────────┘
```

`pipeline.py` wires the stages together and is the only place that knows about
the filesystem (module resolution) and about entry points.

---

## Modules

| File | Responsibility |
| --- | --- |
| `tokens.py` | `Tok` enum, keyword table, human-readable token descriptions |
| `lexer.py` | Produces `Token` objects with spans, values and attached doc comments |
| `ast.py` | Frozen-ish dataclasses for every node, plus `walk_expr` |
| `parser.py` | Recursive-descent parser that recovers from errors |
| `diagnostics.py` | `Diagnostic`, `DiagnosticBag`, source snippets, `print_diagnostics` |
| `types.py` | `TypeStore`: interning of type descriptors (`Ty`) |
| `sema.py` | Symbol collection, type checking, method resolution, interface tables |
| `bytecode.py` | `Op` codes, `FunctionCode`, `Module`, `.fasc` serialization |
| `compiler.py` | AST → bytecode, constant folding, jump patching, line tables |
| `vm.py` | Stack machine, intrinsics, closures, tasks, runtime values |
| `natives.py` | Native functions (`NATIVE` table) exposed through `extern` |
| `pipeline.py` | `compile_source`, `compile_files`, `run_source`, module resolution |
| `cli.py` | `fas` subcommands |
| `format.py` | Source reindenter used by `fas fmt` |
| `lint.py` | `L0601`–`L0610` static warnings |
| `testing.py` | `fas test` discovery and execution |
| `docs.py` | `fas doc` HTML generation |
| `serialize.py` | `.fasc` reading and writing helpers |
| `web.py` | `fas web`: landing page, downloads, Markdown rendering and the playground API |

---

## Stage notes

### Lexer

The lexer keeps *raw* and *significant* token streams: newlines are tokens, and
the parser maintains two cursors (`raw` and `sig`) plus a mapping between them.
This is what lets `Name { field: value }` be a structure literal while
`if cond { ... }` opens a block — the parser can look ahead across newlines.

Doc comments are accumulated into `Token.doc`, which the parser attaches to the
declaration that follows.

### Parser

Statements are newline-terminated. To handle that without a separate
newline-insertion pass, the parser calls `end_statement()` between statements
and `skip_newlines()` where a continuation is legal.

Error recovery happens at two levels:

* `_synchronize_statement()` skips to the end of the current statement.
* `_resync_sig()` re-aligns the significant cursor after the parser has moved the
  raw cursor behind its back (used after speculative parsing and inside call
  arguments).

Ambiguities are resolved with small speculative helpers:

| Helper | Question it answers |
| --- | --- |
| `_is_lambda_head()` | Does `(...)` continue into `=>`? |
| `_looks_like_struct_literal()` | Does `{ ... }` contain `field: value`? |
| `_try_type_args()` | Is `<...>` a type argument list or a comparison? |
| `save()` / `restore()` | Backtracking for `else`, trailing blocks, etc. |

### Semantic analysis

`SemanticAnalyzer.analyze()` runs in three passes:

1. **Header collection** — every module's exports, structures, enumerations and
   interfaces are registered, so declaration order never matters.
2. **Body collection** — function signatures, method tables and `impl` blocks.
3. **Checking** — bodies are type checked, expression types are recorded in
   `expr_types` keyed by `id(node)`, and interface dispatch tables are filled in.

Two globals exist to make `import std.math` usable as `math`:

* `self.globals` maps unqualified names to symbols.
* `ModuleInfo.exports` maps each module's own exports.

A name lookup prefers the current scope, then globals. Module-qualified access
(`math.sqrt`) resolves through the `MODULE` symbol so that a keyword-shaped
module name such as `async` works exactly like an ordinary one.

`TypedProgram` is the hand-off to the compiler: it holds functions, methods,
structures, enumerations, interfaces, the entry point and the expression type
map.

### Compiler

Constants are interned per function code. Jumps use fixed 4-byte absolute
targets, because operands are variable-length and cannot be patched in place.

Control flow is lowered to jumps with explicit stack discipline: every statement
leaves exactly the stack it found, and blocks record a high-water mark
(`_next_slot`) so locals can be recycled.

Lambdas are compiled into their own `FunctionCode`; captured locals become
leading parameters, and the closure is created with `MAKE_CLOSURE` after the
captured values are pushed. Compiling a lambda saves and restores the enclosing
function's scope, slot marks, patch queue and line — a block written after a
lambda must not inherit the lambda's bookkeeping.

### VM

The VM is a straightforward stack machine.

* Values are Python objects: `FList`, `FMap`, `FSet`, `FTuple`, `FStruct`,
  `FVariant`, plus plain `int`, `float`, `str`, `bool`.
* `_normalize()` turns the VM's internal `FVariant`s back into the canonical
  `Option`/`Result` ids after any call that can produce one. Skipping it makes
  `match` arms fall through *silently* — the single most expensive bug class in
  this codebase.
* Native functions live in `natives.py` and are looked up by name through the
  intrinsic table.
* `spawn` creates a child `VM` with a copy of the globals and a copy of the
  stdout/stderr handles, runs it on a daemon thread, and returns a `Task` whose
  `await` joins the thread and re-raises its error.

---

## Invariants worth knowing

1. **Diagnostics never cascade.** A stage only runs when the previous one
   produced no errors, so users see the first real problem, not the fiftieth
   symptom.
2. **Every symbol has a module index.** `Symbol.module` is used by the compiler
   to pick the right function when two modules export the same name
   (`std.fs.join` and `std.string.join` both exist).
3. **The standard library is written in FAS+.** `stdlib/std/*.fas` is compiled
   through exactly the same pipeline as user code, which means the tests in
   `tests/stdlib/` cover both the library and the compiler.
4. **The formatter is idempotent.** `fas fmt` output re-formatted must not
   change; `fas fmt --check` fails when a file is not formatted.

---

## The website (`fas web`)

`web.py` is a `ThreadingHTTPServer` built on the standard library. It serves
three things from one process:

* `web/` as static files (one HTML page, one stylesheet, one script),
* the repository's Markdown documentation, rendered by a small in-repo
  Markdown subset renderer (`render_markdown`),
* a JSON API that compiles and runs submitted source with the same pipeline and
  VM as the CLI.

Downloads are built in memory from the repository itself, so a download can
never drift from the code that is running. Two formats come out of the same
tree: a `.tar.gz` that `install.sh` unpacks (it needs nothing but `tar`, and
keeps `bin/fas` executable) and a `.zip` for offline installs and Windows.

`install.sh` is a template rendered per request. It embeds the origin the
visitor actually reached — `Host`, corrected by `X-Forwarded-Proto` and
`X-Forwarded-Host` when a reverse proxy is in front — so
`curl -fsSL https://any-domain/install.sh | sh` works on any deployment. The
landing page uses the same trick with a `__FAS_ORIGIN__` placeholder in the
HTML, substituted by the server (or by `--public URL` during `--build`).
Packed files get a fixed `mtime` (`SOURCE_DATE_EPOCH`), which keeps builds
reproducible and stays inside the zip format's 1980 lower bound.

Playground executions
set `VM.step_budget` and a `SIGALRM` timer, so a program with an infinite loop
returns `R0031` instead of occupying the server; `fas run` leaves both unset.

Three install routes share one `install_bundle()`: `install.sh` (POSIX shell),
`install.ps1` (PowerShell) and `install.json` (version, byte counts, SHA-256 of
the tarball and both install commands, for packaging and mirrors). Both scripts
verify the digest before unpacking, and the checksum is also served standalone.
`fas upgrade` re-fetches `install.sh` from the origin recorded in
`$FAS_HOME/install-source`; `fas doctor` prints the resolved versions, install
location, PATH link and package digest, so a broken install is diagnosable
without guesswork.

`fas web --build DIR` writes the same pages as a static site for hosting, with
both archives in `DIR/download/` and `install.sh` beside them. The playground's
API endpoints are absent there, which is why the page degrades to the editor
plus a "download" prompt. Pass `--public https://your.domain` (or set
`FAS_PUBLIC_URL`) so the exported one-liner names a reachable host.

## Testing strategy

* `tests/language/` — the language itself: operators, control flow, functions,
  closures, structures, enums, interfaces, collections.
* `tests/stdlib/` — one file per area of the standard library.
* `fas test tests/` runs every `test_*` function in a fresh VM and reports
  `<file>::<function>`.

New behaviour should come with a test in the appropriate directory; the test
suite is the regression net for the whole compiler.
