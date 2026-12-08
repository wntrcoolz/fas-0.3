# FAS+ Language Specification (v0.3)

This document describes the language the reference implementation implements.
It is written to be precise enough that a second implementation could be built
from it, and it is kept honest: every statement here is exercised by the test
suite in `tests/`.

FAS+ is a statically typed, expression-oriented language. It compiles to a
compact bytecode format (`.fasc`) that the bundled virtual machine executes.

---

## 1. Lexical structure

### 1.1 Source encoding

Source files are UTF-8. A file is a sequence of lines; lines matter, because
newlines terminate statements (see §2.3).

### 1.2 Tokens

| Category | Examples |
| --- | --- |
| Identifiers | `count`, `total_items`, `_tmp` |
| Keywords | `function`, `let`, `var`, `const`, `if`, `else`, `match`, `for`, `while`, `loop`, `return`, `break`, `continue`, `struct`, `enum`, `interface`, `impl`, `import`, `pub`, `async`, `await`, `spawn`, `extern`, `type`, `unsafe`, `where`, `in`, `self` |
| Integer literals | `42`, `1_000_000`, `0xFF`, `0b1010`, `0o755` |
| Float literals | `3.5`, `1e9`, `2.5e-3` |
| String literals | `"text"`, `"escaped \" quote"`, `"line\nbreak"` |
| Character literals | `'a'`, `'\n'` |
| Booleans | `true`, `false` |

Note that `box`, `object`, `map` and `set` are **reserved** and cannot be used as
identifiers.

### 1.3 Comments

```fas
// A line comment.

/// A documentation comment. It attaches to the next declaration and is
/// rendered by `fas doc`.
```

A doc comment that is followed by a blank line is discarded rather than attached
to the following item.

### 1.4 Operators

```
+  -  *  /  %        arithmetic
== != <  <= >  >=    comparison
&& || !              logical
&  |  ^  ~  << >>    bitwise
=  += -= *= /= %=    assignment (statements only)
.. ..=               ranges (exclusive, inclusive)
=>                   lambda / match arm
->                   return type
?                    error propagation
.  ::                member access
```

---

## 2. Declarations

### 2.1 Functions

```fas
function add(a: Int, b: Int) -> Int {
    return a + b
}
```

* Parameter types are required; the return type may be omitted, in which case it
  is inferred from the body (`Unit` when the body produces no value).
* Parameters may declare default values, which must be written with `=`:

  ```fas
  function greet(name: String = "world") -> String {
      return "hello, " + name
  }
  ```

* Calls may name arguments. Named arguments must also use `=`:

  ```fas
  add(b = 2, a = 1)
  ```

* Generic parameters are written after the name and are unconstrained unless a
  `where` clause is given:

  ```fas
  function identity<T>(value: T) -> T {
      return value
  }
  ```

* `pub` exports a declaration from a module. Impl methods are `pub` individually.
* `extern "symbol" function name(...)` declares a function implemented by the
  runtime; this is how the standard library reaches native code.

### 2.2 Structures and methods

```fas
pub struct Point {
    x: Int,
    y: Int,
}

impl Point {
    function length_squared() -> Int {
        return self.x * self.x + self.y * self.y
    }
}

impl<T> Box<T> {
    function get() -> T {
        return self.value
    }
}
```

* `self` is implicit: methods never declare it in the parameter list, and it is
  always the first argument at the bytecode level.
* Value types copy; collections move. A method that mutates its receiver (for
  example `List.push`) requires a `var` binding, otherwise the analyzer raises
  `E0288`.
* Associated functions that do not use `self` are called through the type:
  `Stack<Int>.new()`.

### 2.3 Statements

Statements are terminated by a newline or `;`. A trailing expression in a block
becomes the block's value:

```fas
function sign(n: Int) -> Int {
    match n > 0 {
        true => 1,
        false => 0,
    }
}
```

`if`, `match`, `while`, `for` and `loop` are statements only when they produce
no value in statement position. `break` and `continue` are the only statements
that cannot appear in tail position.

The `assert` statement accepts the bare form:

```fas
assert 2 + 2 == 4
assert value > 0
```

### 2.4 Enumerations

```fas
enum Shape {
    Circle(Float),
    Square(Float),
    Empty,
}
```

Variants carry at most a fixed list of payloads and are matched exhaustively
when the enumeration is known. `Option<T>` and `Result<T, E>` are enumerations
built into the prelude, with the shorthand constructors `Some`/`None` and
`Ok`/`Err`.

### 2.5 Interfaces

```fas
interface Valued {
    function value() -> Int
}

impl Valued for Item {
    function value() -> Int {
        return self.quantity * 12
    }
}
```

Interface methods dispatch on the runtime type of the receiver; a call on an
interface-typed value compiles to `CALL_INTERFACE`.

### 2.6 Modules

```fas
import std.math
import std.collections
```

An import binds the last path segment as a module name. Modules live on disk as
`<root>/<segment>/<segment>.fas`. The standard library root is `stdlib/`, so
`import std.async` resolves to `stdlib/std/async.fas`.

Module members are reached through a dotted path and validated statically:

```fas
math.sqrt(2.0)
collections.Stack<Int>.new()
```

`std.async` exports names that are keywords in other positions; `async`,
`std.type` and `std.match` therefore use the same dotted syntax and need no
escaping.

---

## 3. Types

### 3.1 Primitives

| Type | Description |
| --- | --- |
| `Int` | 64-bit signed integer |
| `Int8` … `Int64`, `UInt8` … `UInt64` | sized integers |
| `Float`, `Float32`, `Float64` | IEEE-754 floating point |
| `Bool` | `true` / `false` |
| `Char` | one Unicode code point |
| `String` | immutable UTF-8 text |
| `Unit` | the empty value |

### 3.2 Collections

```fas
[T]            list
{K: V}         map
{T}            set
[T; N]         fixed-size array
(T, U)         tuple, stored as a sequence
T?             optional shorthand for Option<T>
```

Maps, sets and lists are move types: assignment transfers ownership and a later
read raises `E0238`.

### 3.3 Type conversions

```fas
Int(3.9)       // 3
Float(7)       // 7.0
String(42)     // "42"
Char(65)       // 'A'
Byte(300)      // runtime error: out of range
```

### 3.4 Type inference

Local bindings infer their type from the initializer. Empty collections need an
annotation, or an `expected` type from the surrounding expression:

```fas
let counts: Map<String, Int> = Map()
let empty: [Int] = []
```

---

## 4. Expressions

### 4.1 Lambdas

```fas
let double = (n: Int) => n * 2
let no_args = () => 42
let block_body = (n: Int) => {
    let doubled = n * 2
    doubled + 1
}
```

Lambdas capture by value: the captured variables are passed as leading
arguments to the compiled closure, and mutations to captured copies do not
escape the closure.

### 4.2 Control flow expressions

`if` and `match` produce values when every branch produces one:

```fas
let label = if value > 0 { "positive" } else { "not positive" }
let parity = match n % 2 { 0 => "even", _ => "odd" }
```

Match arms bind payloads positionally and support `_`:

```fas
match shape {
    Shape.Circle(radius) => { print(radius) },
    Shape.Square(side) => { print(side) },
    Shape.Empty => { print("nothing") },
}
```

An arm that needs several statements uses a block; an arm that assigns uses a
block as well (`=> { label = "x" }`), because assignment is a statement.

### 4.3 Ranges

```fas
for i in 0..10 { }      // 0 through 9
for i in 1..=3 { }      // 1 through 3
```

### 4.4 Error propagation

The `?` operator unwraps an `Ok`/`Some` and returns the `Err`/`None` from the
enclosing function:

```fas
function transfer(...) -> Result<(Account, Account), BankError> {
    let after_withdraw = withdraw(from, amount)?
    let after_deposit = deposit(to, amount)?
    return Ok((after_withdraw, after_deposit))
}
```

### 4.5 Concurrency

```fas
let handle = spawn expensive()      // Task<T>
let value = await handle            // T

async function slow() -> Int { ... }
let task = slow()                   // Task<Int>
```

`spawn` runs its operand on a new OS thread with a copy of the globals; `await`
blocks until that thread finishes and re-raises its error.

---

## 5. Memory model

FAS+ separates values from resources:

* **Value types** (`Int`, `Float`, `Bool`, `Char`, `String`, structures made of
  value types) copy on assignment.
* **Move types** (`[T]`, `{K: V}`, `{T}`, `Task<T>`) transfer ownership. After a
  move the source binding may not be read; the analyzer reports `E0238`.
* Cloning is explicit: `value.clone()`.

There is no garbage collector to reason about: the VM keeps reference counts,
and a value lives as long as some binding holds it.

---

## 6. Diagnostics

Errors carry stable codes so tooling and documentation can refer to them:

| Range | Meaning |
| --- | --- |
| `E0001`–`E0099` | lexical errors |
| `E01xx` | parse errors |
| `E02xx` | name resolution, types, ownership |
| `C0001` | internal compiler error |
| `R00xx` | runtime errors |
| `L06xx` | lint warnings |

Format:

```
error[E0242]: module `std.math` has no member `sqrt2`
 --> src/main.fas:4:12
  |
4 |     math.sqrt2(2.0)
  |          ^^^^^
 help: Check the spelling, or read the module documentation.
```

Exit codes are `0` for success, `1` for a compile/runtime/lint failure and `2`
for a usage error.

---

## 7. Bytecode

A `.fasc` file is:

```
magic   b"FASC"          4 bytes
version u16 big-endian   1
flags   u16 big-endian   0
length  u32 big-endian   payload length in bytes
payload                  UTF-8 JSON module description
```

The JSON payload contains the constant pool, structure and variant layouts,
function bodies (with line tables) and the intrinsic name table. Function bodies
are bytecode with variable-length operands, except jump targets, which are
always fixed-width 32-bit big-endian absolute offsets so that they can be
patched after emission. `fas disasm` renders the same structure as text;
`fas disasm --json` gives it machine-readable form.
