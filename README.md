# FAS+ (Fast And Simple)

A small, statically typed language that compiles to its own bytecode and runs on
a bundled virtual machine. Tools, not magic: one Python toolchain, a real type
checker, a formatter, a linter, a test runner, a documentation generator, and a
standard library written in FAS+ itself.

```fas
import std.async

struct Point {
    x: Int,
    y: Int,
}

impl Point {
    function length_squared() -> Int {
        return self.x * self.x + self.y * self.y
    }
}

async function compute() -> Int {
    return 42
}

function main() {
    let p = Point { x: 3, y: 4 }
    print(p.length_squared())                       // 25
    print(async.parallel_map([1, 2], (n: Int) => n * n))  // [1, 4]
    print(await compute())                          // 42
}
```

```bash
./bin/fas run examples/hello.fas
```

No installation, no dependencies: Python 3.11+ is enough.

---

## Contents

* [Quick start](#quick-start)
* [The toolchain](#the-toolchain)
* [Language tour](#language-tour)
* [Standard library](#standard-library)
* [Project layout](#project-layout)
* [Install](#install)
* [The website and playground](#the-website-and-playground)
* [Testing](#testing)
* [Using FAS+ from an AI builder](#using-fas-from-an-ai-builder)
* [Documentation](#documentation)
* [Status](#status)

---

## Quick start

Install it the way the website does — one line, from any terminal:

```bash
curl -fsSL https://your-host/install.sh | sh
fas version
fas run examples/hello.fas
```

Or run it from a checkout, with no installation at all:

```bash
git clone <this repository> && cd FAST
./bin/fas version
./bin/fas run examples/hello.fas
```

Scaffold a project:

```bash
./bin/fas new myproject
cd myproject
../bin/fas run src/main.fas
```

`fas new` writes a `fas.toml` manifest and a `src/main.fas` entry point:

```toml
[package]
name = "myproject"
version = "0.1.0"
entry = "src/main.fas"

[dependencies]
```

---

## The toolchain

| Command | What it does |
| --- | --- |
| `fas run FILE [-- ARGS...]` | Compile and execute. Arguments after `--` reach `std.process.arguments()`. |
| `fas check FILE` | Type-check and report diagnostics without running. |
| `fas build FILE` | Emit portable `.fasc` bytecode next to the source. |
| `fas disasm FILE [--json]` | Print bytecode disassembly (`.fas` or `.fasc`), human or machine readable. |
| `fas fmt FILE... [--check]` | Format sources; `--check` only reports what would change. |
| `fas lint FILE...` | Static-analysis warnings (`L0601`–`L0610`). |
| `fas test [DIR]` | Discover and run every `test_*` function. |
| `fas doc DIR` | Generate HTML documentation into `docs/api`. |
| `fas new NAME` | Scaffold a project. |
| `fas add PKG[@VER]` | Record a dependency in `fas.toml`. |
| `fas web [--port N] [--public URL]` | Serve the website: landing page, terminal installer, downloads and a browser playground. |
| `fas doctor` | Report the Python version, install location, PATH and package checksum. |
| `fas upgrade [URL]` | Re-run the installer to update FAS+ in place. |
| `fas web --build DIR [--public URL]` | Write a static copy of the site for any static host. |

Exit codes: `0` success, `1` compile/runtime/lint failure, `2` usage error.

Diagnostics are precise and carry stable codes:

```
error[E0242]: module `std.math` has no member `sqrt2`
 --> main.fas:4:12
  |
4 |     math.sqrt2(2.0)
  |          ^^^^^
 help: Check the spelling, or read the module documentation.
```

---

## Language tour

**Bindings.** `let` is immutable, `var` mutable, `const` is inlined at each use.

```fas
let name = "FAS+"
var count = 0
count += 1
const LIMIT: Int = 10
```

**Functions** take typed parameters, may have default values, and may be
generic.

```fas
function greet(name: String = "world") -> String {
    return "hello, " + name
}

function identity<T>(value: T) -> T {
    return value
}
```

**Closures.** `(n: Int) => n * 2`, `() => 42`, block bodies allowed.

```fas
let squares = [1, 2, 3].map((n: Int) => n * n)   // [1, 4, 9]
```

**Control flow as expression.**

```fas
let label = if count > 0 { "some" } else { "none" }
let parity = match n % 2 { 0 => "even", _ => "odd" }
for i in 0..10 { }     // 0..9
for i in 1..=3 { }     // 1..3
```

**Data.**

```fas
struct Point { x: Int, y: Int }

enum Shape {
    Circle(Float),
    Square(Float),
    Empty,
}

let p = Point { x: 1, y: 2 }
let s = Shape.Circle(2.0)
```

**Interfaces** dispatch at run time.

```fas
interface Valued {
    function value() -> Int
}

impl Valued for Item {
    function value() -> Int { return self.quantity * 12 }
}
```

**Errors as values.** `?` returns early; `match` or `unwrap_or` handles the rest.

```fas
function transfer(from: Account, to: Account, amount: Int) -> Result<(Account, Account), BankError> {
    let after_withdraw = withdraw(from, amount)?
    let after_deposit = deposit(to, amount)?
    return Ok((after_withdraw, after_deposit))
}
```

**Memory.** Value types copy (`Int`, `String`, structures of value types);
collections *move* — after `let b = a` for a list, `a` can no longer be read.
Cloning is explicit (`.clone()`), and the type checker enforces it.

**Concurrency.**

```fas
let handle = spawn (6 * 7)      // Task<Int>, runs on a real thread
let value = await handle        // 42, errors are re-raised here
```

---

## Standard library

All written in FAS+, all covered by the tests in `tests/stdlib/`.

| Module | Highlights |
| --- | --- |
| `std.core` | `min`, `max`, `clamp`, `map_list`, `filter_list`, `reduce_list`, `repeat` |
| `std.math` | `PI`, `sqrt`, `sin`, `gcd`, `is_prime`, `mean`, `lerp`, `remap` |
| `std.string` | `pad_start`, `capitalize`, `title_case`, `reverse`, `count_occurrences` |
| `std.collections` | `Stack<T>`, `Queue<T>`, `unique`, `chunk`, `zip`, `group_by`, `counts` |
| `std.fs` | `read_text`, `write_text`, `read_lines`, `exists`, `join`, `parent` |
| `std.json` | `encode`, `encode_pretty`, `decode`, `field`, `int_field` |
| `std.encoding` | hex and base64, both directions, with `Result` on bad input |
| `std.crypto` | `sha256`, `md5`, `fingerprint`, `constant_time_equals` |
| `std.time` | `monotonic_ms`, `now_ms`, `measure`, `format_duration`, `format_long` |
| `std.process` | `arguments`, `env`, `env_or`, `exit`, `program_name` |
| `std.async` | `parallel_map`, `parallel_for`, `join_all`, `value_or` |
| `std.thread` | `yield_now`, `sleep_ms`, `cpu_count`, `run_load` |

Full reference: [`docs/reference/stdlib.md`](docs/reference/stdlib.md).
Generated HTML for every public item: `./bin/fas doc stdlib` → `docs/api/`.

---

## Project layout

```
bin/fas                the `fas` launcher (no install needed)
fasplus/               the toolchain
  lexer.py  parser.py  sema.py  compiler.py  vm.py
  natives.py           native functions exposed through `extern`
  pipeline.py          compile_source / run_source / module resolution
  cli.py  format.py  lint.py  testing.py  docs.py  serialize.py
stdlib/std/*.fas       the standard library, written in FAS+
tests/                 the regression suite (106 tests, `fas test tests/`)
examples/              complete programs
web/                   the website: landing page, logo, playground, stylesheet, script
docs/                  specification, architecture, reference, tutorials, generated API
```

A `.fasc` file is `b"FASC"`, a 2-byte version, 2 bytes of flags, a 4-byte
payload length and a JSON module description containing the constant pool,
structure/variant layouts and bytecode with line tables.

---

## Install

The site's install path is a single command. Nothing is unzipped by hand:

```bash
curl -fsSL https://your-host/install.sh | sh
```

`install.sh` is generated per request: it names the host you reached (honouring
`X-Forwarded-Proto` and `X-Forwarded-Host`), downloads `fasplus-0.3.0.tar.gz`,
unpacks it into `~/.fasplus`, symlinks `~/.local/bin/fas`, and prints the PATH
line to add if the command is not found. It needs `python3` (3.11+) and `tar` —
both present on macOS and virtually every Linux box. Re-running it upgrades.

Windows uses the same site with a PowerShell installer:

```powershell
irm https://your-host/install.ps1 | iex
```

It unpacks to `%USERPROFILE%\.fasplus`, writes a `fas.cmd` shim and adds it to
the user PATH.

Both installers verify the archive's SHA-256 before unpacking; the digest is
published at `/download/fasplus-0.3.0.tar.gz.sha256` and in `/install.json`,
which also lists the version, sizes and both install commands. Set `FAS_HOME`
to install elsewhere and `FAS_BASE` to mirror the download. The tarball and the
zip are both served for people who would rather inspect first, and `fas doctor`
reports what an installation actually got.

## The website and playground

`fas web` serves the whole site from the same process that serves downloads and
runs code in the browser playground:

```bash
./bin/fas web                          # http://localhost:8000
./bin/fas web --port 9000              # another port
./bin/fas web --public https://fas.plus  # bake a real origin into the one-liner
./bin/fas web --build site/            # static copy, no live execution
```

What it serves:

| Route | Contents |
| --- | --- |
| `/` | landing page: the terminal one-liner, toolchain overview, language tour, playground |
| `/install.sh` | the installer, rendered with the origin of the request that asked for it |
| `/download/fasplus-0.3.0.tar.gz` | the toolchain as a tarball — what `install.sh` unpacks |
| `/download/fasplus-0.3.0.zip` | the same tree zipped, for offline and Windows installs |
| `/docs/{tour,language,stdlib,architecture,readme}` | the repository's Markdown docs, rendered inside the site chrome |
| `/api/run` | `POST {"source": "..."}` → compiles and runs it, returns stdout, stderr, timing |
| `/api/format` | `POST {"source": "..."}` → formatted source |
| `/api/examples`, `/files/*.fas` | the example programs, loaded by the playground's picker |

The playground runs the real compiler and VM: a program that fails to type-check
shows the same `E0231` diagnostic a local `fas check` would. Runs are capped at
800,000 instructions and five seconds so a runaway loop cannot pin the server —
`fas run` has no such limit.

The generated HTML for `/` keeps the string `__FAS_ORIGIN__` where the host
belongs; the server substitutes it per request, and `--build` substitutes
`--public` (or `FAS_PUBLIC_URL`) at export time. The site has no build step and
no dependencies: HTML, one CSS file, one JavaScript file, two SVG logos and
`fasplus/web.py`.

## Testing

```bash
./bin/fas test tests/
```

```
ok   basics::test_integer_arithmetic
ok   basics::test_float_arithmetic
...
106 passed, 0 failed, 106 total
```

A test is a top-level `function test_something()`; it passes when it returns
normally and fails when it panics, fails an `assert`, or hits a runtime error.
Tests run on the same pipeline as production code, so a test cannot pass by
taking a different path.

```fas
function test_pad() {
    assert string.pad_start("7", 3, "0") == "007"
}
```

---

## Using FAS+ from an AI builder

FAS+ is designed to be a good target for an AI that writes code: the grammar is
small, errors are specific, and the whole toolchain is deterministic and fast.
The practical recipe is a **write → check → fix → test** loop where the agent
never has to guess whether its output is valid.

### 1. Give the agent the two documents it actually needs

Point it at:

* `docs/specification/language.md` — syntax, types, ownership, concurrency.
* `docs/reference/stdlib.md` — every function and method it may call.

Those two are enough to write correct FAS+. The tutorial
(`docs/tutorials/tour.md`) is the best few-shot example source: it is a sequence
of small, runnable programs.

### 2. Make `check` the agent's compile step

```bash
./bin/fas check out/main.fas
```

Exit `0` means the program type-checks. Anything else is a structured
diagnostic with a code, a line:column, a snippet and a `help:` line — the ideal
shape for an automated repair loop. Tell the agent the rules:

* Never edit anything except the file named in the diagnostic.
* `E0xxx` errors are its mistake; `C0001` is a compiler bug worth reporting
  rather than working around.
* Run `check` again after each fix, until it exits `0`.

### 3. Make `test` the agent's acceptance criterion

Have the agent write tests alongside the program:

```fas
// in out/main.fas
function test_total_is_sum_of_items() {
    assert total([Item { name: "a", quantity: 2, category: Category.Tool }]) == 24
}
```

```bash
./bin/fas test out/main.fas
```

The report is per-function (`file::test_name`), so the agent can tell exactly
which behaviour broke. A task is done when `check` exits 0 *and* `test` reports
`0 failed`.

### 4. Let the formatter and linter clean up

```bash
./bin/fas fmt out/main.fas --check   # 1 if the file is not formatted
./bin/fas fmt out/main.fas
./bin/fas lint out/main.fas          # L0601-L0610 warnings
```

Warnings never fail the build, so the agent can treat them as suggestions
(unused bindings, `var` that could be `let`, float equality, and so on).

### 5. Use the compiler as an oracle for its own output

Because the pipeline is `lex → parse → type → bytecode → run`, an agent can
verify assumptions cheaply:

```bash
./bin/fas disasm out/main.fas | head -20   # what did my code become?
./bin/fas build out/main.fas               # out.fasc, a portable artifact
./bin/fas disasm out.fasc                  # inspect the compiled artifact
```

### A worked example prompt

> Write `out/report.fas` in FAS+, language version 0.3.
>
> - Read `docs/specification/language.md` (syntax) and
>   `docs/reference/stdlib.md` (available functions) first. Do not use anything
>   that is not listed there.
> - The program must read a JSON file named by its first argument
>   (`std.process.arguments()`), print one line per record using
>   `std.json.decode` + `json.string_field`, and exit with status 1 on a missing
>   file using `std.process.exit`.
> - Add `test_*` functions covering an empty file, one record, and invalid JSON.
> - Finish only when `./bin/fas check out/report.fas` exits 0,
>   `./bin/fas test out/report.fas` reports zero failures, and
>   `./bin/fas fmt --check out/report.fas` exits 0.

### Why this works well with a small language

| Property | Benefit for an agent |
| --- | --- |
| One entry point (`main`) and one file format | no build-system archaeology |
| Static types with inference | mistakes surface at `check`, not at 3 a.m. |
| Stable diagnostic codes | reliable programmatic repair |
| Explicit ownership | the agent cannot silently alias a list |
| Stdlib written in the language | every library behaviour is readable source |
| Fast startup (~150 ms) | hundreds of check/test cycles per task |
| Idempotent formatter | diffs stay small and reviewable |

### Wiring it into an agent harness

The CLI is the whole API, so any shell-capable agent works:

```python
import subprocess, pathlib

def check(path: pathlib.Path) -> tuple[bool, str]:
    result = subprocess.run(
        ["./bin/fas", "check", str(path)],
        capture_output=True, text=True, cwd="/path/to/FAST",
    )
    return result.returncode == 0, result.stdout + result.stderr

def run_tests(path: pathlib.Path) -> tuple[bool, str]:
    result = subprocess.run(
        ["./bin/fas", "test", str(path)],
        capture_output=True, text=True, cwd="/path/to/FAST",
    )
    return result.returncode == 0, result.stdout + result.stderr
```

Loop until both return `True`, feeding the captured diagnostics back to the
model verbatim — they are already written for a human reader, which makes them
good repair hints for a model as well.

For a purely in-process integration (no subprocess), import the pipeline:

```python
import sys
sys.path.insert(0, "/path/to/FAST")

from fasplus.pipeline import run_source
from fasplus.diagnostics import print_diagnostics
import io

out, err = io.StringIO(), io.StringIO()
code, result = run_source(source_text, stdout=out, stderr=err)
if code != 0:
    print_diagnostics(result.diagnostics, result.sources, stream=sys.stderr)
```

---

## Documentation

| Document | Contents |
| --- | --- |
| [`docs/specification/language.md`](docs/specification/language.md) | the language, precisely |
| [`docs/architecture/implementation.md`](docs/architecture/implementation.md) | how the compiler and VM are built |
| [`docs/reference/stdlib.md`](docs/reference/stdlib.md) | every standard library item |
| [`docs/tutorials/tour.md`](docs/tutorials/tour.md) | twenty-minute hands-on tour |
| `docs/api/index.html` | generated API docs |

```bash
./bin/fas doc stdlib
```

---

## Examples

| File | Shows |
| --- | --- |
| `examples/hello.fas` | the smallest program |
| `examples/fizzbuzz.fas` | functions, `match`-free branching, `1..=20` |
| `examples/inventory.fas` | structs, enums, interfaces, higher-order helpers |
| `examples/bank.fas` | `Result`, the `?` operator, tagged errors |
| `examples/concurrency.fas` | `spawn`, `await`, `async function`, `parallel_map` |
| `examples/wordcount.fas` | command-line arguments, file IO, maps |
| `examples/todo.fas` | a small stateful CLI app |

---

## Status

Version 0.3.0, language version 0.3.

* Compiler, VM, CLI, formatter, linter, test runner and doc generator are
  implemented and exercised by 106 tests.
* The standard library has thirteen modules.
* Concurrency is real (OS threads), with `Task<T>`, `spawn`, `await` and
  `async function`.
* Not implemented: a package registry (`fas add` records dependencies but does
  not download them), a general mutex, and garbage-collected cycles.

The test suite is the source of truth for what works:

```bash
./bin/fas test tests/
```
